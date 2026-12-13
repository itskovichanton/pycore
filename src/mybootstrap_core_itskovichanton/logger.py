"""
Логирование приложения: JSON-файлы с ротацией, исходящие HTTP-сессии со статистикой,
декоратор ``@log`` для методов.

``LoggerService`` — bean; глобальный ``logger_service`` заполняется из ``di.injector()``.
"""
import fcntl
import functools
import gzip
import logging
import logging.handlers
import os
import re
import shutil
import threading
import time
import traceback
import uuid
from collections import deque, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from logging import Logger
from typing import Protocol

import requests
from pythonjsonlogger import jsonlogger
from requests import Session
from requests.adapters import HTTPAdapter
from src.mybootstrap_ioc_itskovichanton import ioc
from src.mybootstrap_ioc_itskovichanton.config import ConfigService
from src.mybootstrap_ioc_itskovichanton.ioc import bean
from urllib3 import Retry

import queue
from src.mybootstrap_core_itskovichanton import alerts
from src.mybootstrap_core_itskovichanton.alerts import Alert
from src.mybootstrap_core_itskovichanton.events import event_bus
from src.mybootstrap_core_itskovichanton.structures import CaseInsensitiveDict
from src.mybootstrap_core_itskovichanton.utils import trim_string, to_dict_deep, singleton, generate_uid, \
    UrlCheckResult, check_url_availability_by_url, is_listable


@dataclass
class RequestStats:
    times: deque = field(default_factory=lambda: deque(maxlen=200))
    connection_success_count: int = 0
    last_time: float = None
    connection_fail_count: int = 0
    err_response_count: int = 0
    connection_problem_actual: bool = False
    err_response_problem_actual: bool = False
    last_err_response: str = None
    response_statuses: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    last_err: str = None
    logger_name: str = None

    @property
    def avg_time(self):
        return sum(self.times) / len(self.times) if self.times else 0.0

    @property
    def max_time(self):
        return max(self.times) if self.times else 0.0

    def summary(self):
        """Сводка по route. ``idle_ms`` — сколько мс в логгер этого route не добавлялась ни одна строка."""
        emitted = _logger_emit_at.get(self.logger_name) if self.logger_name else None
        return {
            "ago_sec": (time.perf_counter() - self.last_time) if self.last_time else None,
            "idle_ms": int((time.perf_counter() - emitted) * 1000) if emitted else None,
            "connection_problem_actual": self.connection_problem_actual,
            "err_response_problem_actual": self.err_response_problem_actual,
            "last_err_response": self.last_err_response,
            "err_response_count": self.err_response_count,
            "connection_success_count": self.connection_success_count,
            "connection_fail_count": self.connection_fail_count,
            "response_statuses": self.response_statuses,
            "last_err": self.last_err,
            "avg_time": self.avg_time,
            "max_time": self.max_time,
        }


class LoggerService(Protocol):
    """Фабрика файловых/Graylog-логгеров и ``requests.Session`` с учётом статистики."""

    def get_session_stats(self):
        ...

    def get_logger_idle(self) -> dict[str, int]:
        """Имя логгера → мс простоя. До первой строки — мс с момента регистрации."""
        ...

    def get_simple_file_logger(self, name) -> Logger:
        ...

    def get_graylog_logger(self, name: str) -> Logger:
        ...

    def get_logged_session(self, logger_name="outgoing-requests", url=None, route=None,
                           error_words_detectors=None, retry: Retry | int | str | None = 0) -> Session:
        ...

    def get_file_logger(self, name: str, encoding: str = "utf-8",
                        formatter=None, max_line_len: int = 3000) -> Logger:
        ...


class SimpleJsonFormatter(jsonlogger.JsonFormatter):
    """
    Одна строка = один валидный JSON-объект.
    Нельзя unescape'ить результат json.dumps — иначе ломаются кавычки/\\n и лог перестаёт быть JSON.
    """

    def __init__(self, *args, trim_values_len=3000, **kwargs):
        super().__init__(*args, **kwargs)
        self.trim_values_len = trim_values_len

    def add_fields(self, log_record, record, message_dict):
        super(SimpleJsonFormatter, self).add_fields(log_record, record, message_dict)
        if not log_record.get('t'):
            log_record['t'] = datetime.now().strftime('%Y-%m-%dT%H:%M:%S.%fZ')

        self.preprocess_log_record(log_record)
        msg = log_record.get("msg")
        if msg and type(msg) != str:
            log_record.pop("msg", None)

        if self.trim_values_len > 0:
            trimmed_e = to_dict_deep(
                log_record,
                value_mapper=lambda _, v: self._sanitize_value(v),
            )
            log_record.clear()
            log_record.update(trimmed_e)

    def _sanitize_value(self, v):
        """Обрезка строк + убрать CR/LF из значений (лог — строго одна строка на запись)."""
        if not isinstance(v, str):
            return v
        v = v.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
        if self.trim_values_len > 0:
            v = trim_string(v, limit=self.trim_values_len)
        return v

    def jsonify_log_record(self, log_record):
        # только валидный JSON; без unescape_str (он превращал \" и \\n в сырой текст)
        return super().jsonify_log_record(log_record)

    def preprocess_log_record(self, log_record):
        ...


logger_service: LoggerService

# Монотонное время последней строки, попавшей в логгер (имя → perf_counter).
_logger_emit_at: dict[str, float] = {}
# Момент регистрации логгера. От него считается простой, пока строк ещё нет.
_logger_since: dict[str, float] = {}


class _RememberEmit(logging.Filter):
    """Запоминает момент, когда в логгер реально добавилась запись."""

    def filter(self, record: logging.LogRecord) -> bool:
        _logger_emit_at[record.name] = time.perf_counter()
        return True


def _watch_emits(logger: Logger) -> Logger:
    _logger_since.setdefault(logger.name, time.perf_counter())
    if not any(isinstance(f, _RememberEmit) for f in logger.filters):
        logger.addFilter(_RememberEmit())
    return logger


def logger_idle_ms() -> dict[str, int]:
    """Простой всех зарегистрированных логгеров, мс.

    После строки — с момента последней записи. До неё — с момента регистрации логгера.
    """
    now = time.perf_counter()
    idle: dict[str, int] = {}
    for name in sorted(_logger_since):
        mark = _logger_emit_at.get(name, _logger_since[name])
        idle[name] = int((now - mark) * 1000)
    return idle


class LogCompressor(Protocol):

    def compress_entry(self, log_type: str, e):
        ...

    def compress(self, log_type: str, file: str) -> str:
        ...


# Подписчик: ``def on_archived(event: LogFileArchived)``.
# Шина вызывается под замком логгера — из обработчика нельзя писать в тот же лог.
EVENT_LOG_FILE_ARCHIVED = "log-file-archived"

# Имя ротированного txt после базового файла: дата, час границы (раз в 2 ч)
# и, если имя занято, время с секундами.
_ROTATED_SUFFIX = re.compile(r"^\d{4}-\d{2}-\d{2}(_\d{2}(-\d{2}-\d{2})?(-\d+)?)?$")


@dataclass(frozen=True)
class LogFileArchived:
    """Готовый gzip-архив одного ротированного лога. ``source`` к этому моменту уже удалён."""

    logger: str | None
    source: str
    archive: str
    label: str


def _gzip_magic(path: str) -> bool:
    """Непустой файл с заголовком gzip. Содержимое целиком не читается."""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 2:
            return False
        with open(path, "rb") as handle:
            return handle.read(2) == b"\x1f\x8b"
    except OSError:
        return False


# Один поток на процесс: упаковка по одному файлу, старт и запись лога его не ждут.
_compress_queue: queue.Queue = queue.Queue()
_compress_thread: threading.Thread | None = None
_compress_guard = threading.Lock()


def _ensure_compress_thread() -> None:
    global _compress_thread
    with _compress_guard:
        if _compress_thread is not None and _compress_thread.is_alive():
            return
        _compress_thread = threading.Thread(target=_compress_worker, name="log-gzip", daemon=True)
        _compress_thread.start()


def _compress_worker() -> None:
    while True:
        handler, src = _compress_queue.get()
        try:
            archived = handler._gzip_and_release(src)
            if archived:
                handler._emit_archived(src, archived)
        except Exception:
            traceback.print_exc()
        finally:
            handler._finish_compress()
            _compress_queue.task_done()


class TimedCompressedRotatingFileHandler(logging.handlers.TimedRotatingFileHandler):
    """Ротация каждые 2 часа по локальным границам (00, 02, …): txt переименовывается сразу, gzip пишет фон.

    Уже лежащие ``.gz`` не удаляются и не перезаписываются. ``when`` / ``interval`` / ``backup_count`` /
    ``archive_type`` в аргументах игнорируются — старые вызовы их ещё передают.
    Ни запись лога, ни ``close`` не ждут gzip: на большом файле остановка процесса
    иначе стоит, пока архив не допишется. Недожатый txt дожимает следующий запуск.
    """

    def __init__(self, filename, when='H', interval=2, backup_count=0, encoding=None, delay=False, utc=False,
                 at_time=None, errors=None, log_compressor: LogCompressor = None, name=None, archive_type="gz"):
        super().__init__(
            filename, when='H', interval=2, backupCount=0,
            encoding=encoding, delay=delay, utc=utc, atTime=at_time, errors=errors,
        )
        self.log_compressor = log_compressor
        self.name = name
        self._recovered = False
        self._compress_pending = 0
        self._compress_lock = threading.Lock()
        self._compress_idle = threading.Event()
        self._compress_idle.set()

    def emit(self, record):
        # Недокатанные ротации прошлого запуска ставятся в очередь, а не жмутся здесь.
        if not self._recovered:
            self._recovered = True
            self.acquire()
            try:
                self._enqueue_pending_rotations()
            except Exception:
                traceback.print_exc()
            finally:
                self.release()
        super().emit(record)

    def wait_compressed(self) -> None:
        """Дождаться упаковки файлов этого хендлера. Shutdown этого не делает."""
        self._compress_idle.wait()

    def close(self):
        # logging.shutdown вызывает close на главном потоке. Ждать gzip здесь
        # нельзя: огромный файл держит остановку воркера до конца архива.
        super().close()

    def doRollover(self):
        now = int(time.time())
        if self.stream:
            self.stream.close()
            self.stream = None

        try:
            self._enqueue_pending_rotations()
            if os.path.isfile(self.baseFilename) and os.path.getsize(self.baseFilename) > 0:
                rotated = self._unique_rotated_path(now)
                os.rename(self.baseFilename, rotated)
                self._enqueue_compress(rotated)
        except Exception:
            # Живой файл уже мог быть переименован. Его не удаляем: дожмёт следующий запуск.
            traceback.print_exc()
        finally:
            if not self.delay:
                self.stream = self._open()
            self._schedule_next(now)

    def _schedule_next(self, now: int):
        dst_now = time.localtime(now)[-1]
        new_rollover_at = self.computeRollover(now)
        while new_rollover_at <= now:
            new_rollover_at += self.interval
        if self.when == 'MIDNIGHT' and not self.utc:
            dst_at = time.localtime(new_rollover_at)[-1]
            if dst_now != dst_at:
                new_rollover_at += -3600 if not dst_now else 3600
        self.rolloverAt = new_rollover_at

    def computeRollover(self, currentTime: int) -> int:
        """Ближайшая локальная граница ``interval`` часов, строго после currentTime."""
        if self.when != "H":
            return super().computeRollover(currentTime)
        step = max(1, int(self.interval // 3600))
        current = datetime.fromtimestamp(currentTime)
        slot = (current.hour // step) * step
        boundary = current.replace(hour=slot, minute=0, second=0, microsecond=0) + timedelta(hours=step)
        if boundary.timestamp() <= currentTime:
            boundary += timedelta(hours=step)
        return int(boundary.timestamp())

    def _period_label(self, now: int) -> str:
        """Локальная дата суток, которые только что закрылись, а не «сейчас» и не interval назад."""
        stamp_at = int(self.rolloverAt) - 1
        if stamp_at > now or stamp_at < 0:
            stamp_at = now
        time_tuple = time.gmtime(stamp_at) if self.utc else time.localtime(stamp_at)
        return time.strftime(self.suffix, time_tuple)

    def _name_free(self, path: str) -> bool:
        return (
                not os.path.lexists(path)
                and not os.path.lexists(path + ".gz")
                and not os.path.lexists(path + ".gz.partial")
        )

    def _unique_rotated_path(self, now: int) -> str:
        candidate = f"{self.baseFilename}.{self._period_label(now)}"
        if self._name_free(candidate):
            return candidate
        try:
            stamp_at = os.path.getmtime(self.baseFilename)
        except OSError:
            stamp_at = now
        time_tuple = time.gmtime(stamp_at) if self.utc else time.localtime(stamp_at)
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time_tuple)
        candidate = f"{self.baseFilename}.{stamp}"
        n = 2
        while not self._name_free(candidate):
            candidate = f"{self.baseFilename}.{stamp}-{n}"
            n += 1
            if n > 10000:
                raise OSError(f"нет свободного имени для ротации {self.baseFilename}")
        return candidate

    def _enqueue_compress(self, path: str) -> None:
        with self._compress_lock:
            self._compress_pending += 1
            self._compress_idle.clear()
        _ensure_compress_thread()
        _compress_queue.put((self, path))

    def _finish_compress(self) -> None:
        with self._compress_lock:
            self._compress_pending -= 1
            if self._compress_pending <= 0:
                self._compress_pending = 0
                self._compress_idle.set()

    def _enqueue_pending_rotations(self):
        directory, base = os.path.split(self.baseFilename)
        directory = directory or "."
        try:
            names = os.listdir(directory)
        except OSError:
            return
        prefix = base + "."
        for name in sorted(names):
            if not name.startswith(prefix):
                continue
            if not _ROTATED_SUFFIX.match(name[len(prefix):]):
                continue
            path = os.path.join(directory, name)
            if os.path.isfile(path) and not os.path.lexists(path + ".gz.lock"):
                self._enqueue_compress(path)

    def _try_lock(self, src: str):
        """Эксклюзивный неблокирующий замок. None — файл уже жмёт другой процесс."""
        try:
            fd = os.open(src + ".gz.lock", os.O_CREAT | os.O_RDWR, 0o644)
        except OSError:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        except OSError:
            os.close(fd)
            return None
        return fd

    def _gzip_and_release(self, src: str) -> str | None:
        """Пишет gzip рядом с txt. txt удаляется после replace архива. Чужой .gz не трогает."""
        if not os.path.isfile(src) or os.path.getsize(src) == 0:
            return None
        lock_fd = self._try_lock(src)
        if lock_fd is None:
            return None
        try:
            dest = self._gz_target(src)
            if not dest:
                print(f"log archive left in place, gzip name busy: {src}", flush=True)
                return None
            if not os.path.lexists(dest):
                self._write_gzip(src, dest)
            elif not _gzip_magic(dest):
                print(f"log archive is not readable, source kept: {src}", flush=True)
                return None
            try:
                os.remove(src)
            except OSError:
                traceback.print_exc()
            return dest
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
            try:
                os.remove(src + ".gz.lock")
            except OSError:
                pass

    def _gz_target(self, src: str) -> str | None:
        """Куда класть gzip: ещё не занятое имя или уже лежащий архив. Битый gz не затирается."""
        dest = src + ".gz"
        if not os.path.lexists(dest) or _gzip_magic(dest):
            return dest
        for n in range(2, 1000):
            alt = f"{src}-{n}.gz"
            if not os.path.lexists(alt) or _gzip_magic(alt):
                return alt
        return None

    def _write_gzip(self, src: str, dest: str):
        partial = dest + ".partial"
        fd = self._open_partial(partial)
        try:
            with os.fdopen(fd, "wb") as raw, open(src, "rb") as inp:
                with gzip.GzipFile(
                        filename=os.path.basename(src),
                        mode="wb",
                        fileobj=raw,
                        mtime=int(os.path.getmtime(src)),
                        compresslevel=1,
                ) as out:
                    shutil.copyfileobj(inp, out, length=1024 * 1024)
                raw.flush()
            os.replace(partial, dest)
        except Exception:
            # Замок наш, значит .partial создали мы. Чужой хвост не удаляем: до него O_EXCL не доходит.
            try:
                os.remove(partial)
            except OSError:
                pass
            raise

    def _open_partial(self, partial: str) -> int:
        """Свой хвост прошлого запуска можно убрать: замок уже у этого процесса."""
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            return os.open(partial, flags, 0o644)
        except FileExistsError:
            os.remove(partial)
            return os.open(partial, flags, 0o644)

    def _emit_archived(self, source: str, archive: str):
        base = os.path.basename(self.baseFilename)
        label = os.path.basename(source)[len(base) + 1:]
        event = LogFileArchived(logger=self.name, source=source, archive=archive, label=label)
        try:
            event_bus.emit(EVENT_LOG_FILE_ARCHIVED, event)
        except Exception:
            traceback.print_exc()


def _adapt_body(body, content_type):
    if body is None:
        return None

    readable = False
    if content_type:
        for x in ("text", "xml", "json"):
            if x in content_type:
                readable = True
                break

    if not readable and isinstance(body, bytes):
        return f"binary[{len(body)}]"

    text = str(body)
    tl = len(text)
    if tl > 10000:
        return text[:10000] + f"...(truncated, total={tl})"
    return text


@dataclass
class SessionStats:
    stats: dict[str, RequestStats] = None
    availability: UrlCheckResult = None


@singleton(ttl=5 * 60)
def _check_url_availability(url, session=None):
    return check_url_availability_by_url(url, session=session)


_extra_log_prefix = "__log__"
_extra_log_prefix_len = len(_extra_log_prefix)


class SessionWithStats(requests.Session):
    """requests.Session: X-Request-ID, лог req/res, счётчики ошибок по route."""

    def __init__(self, name, logger=None, url=None, route=None, error_words_detectors=None,
                 retry: Retry | int | str | None = 0):
        super().__init__()
        self.name = name
        self._stats = defaultdict(RequestStats)
        self._lock = threading.Lock()
        if error_words_detectors and not is_listable(error_words_detectors):
            error_words_detectors = [error_words_detectors]
        self._error_words_detectors = error_words_detectors
        self._logger = logger or logging.getLogger(name)
        self._url = url
        self._route = route
        if retry:
            adapter = HTTPAdapter(max_retries=retry)
            self.mount("https://", adapter)
            self.mount("http://", adapter)

    @property
    def stats(self) -> SessionStats:
        r = SessionStats(stats=self._stats)
        if self._url:
            r.availability = _check_url_availability(self._url, session=self)
        return r

    def request(self, method, url, *args, **kwargs):

        start = time.perf_counter()
        exc = None
        response = None

        # Запоминаем тело запроса
        req_body = kwargs.get("data") or kwargs.get("json") or None
        # HTTP-заголовки без регистра: User-Agent / user-agent — один ключ
        req_headers = CaseInsensitiveDict(kwargs.get("headers") or {})

        if self.name:
            existing_ua = req_headers.get("User-Agent")
            if existing_ua:
                req_headers["User-Agent"] = existing_ua
                req_headers["Service-User-Agent"] = "mbulak:" + self.name
            else:
                req_headers["User-Agent"] = "mbulak:" + self.name
        req_headers["X-Request-ID"] = generate_uid()
        kwargs["headers"] = req_headers
        # requests ignores Session.timeout. Callers set it and expect every
        # request to stop; otherwise a dead host blocks the session lock for
        # the kernel connect timeout.
        if kwargs.get("timeout") is None and getattr(self, "timeout", None) is not None:
            kwargs["timeout"] = self.timeout

        _extra = {k[_extra_log_prefix_len:]: to_dict_deep(v) for k, v in kwargs.items() if
                  k.startswith(_extra_log_prefix)}
        for key in _extra:
            kwargs.pop(_extra_log_prefix + key, None)

        try:
            # requests.Session is not safe for concurrent calls. Actions now run
            # on worker threads, so one session must be used by one thread at a time.
            with self._lock:
                response = super().request(method, url, *args, **kwargs)
            return response
        except Exception as e:
            exc = e
            raise
        finally:
            elapsed = time.perf_counter() - start
            if self._route:
                if callable(self._route):
                    route = self._route(url.split("?")[0])
                else:
                    route = self._route
            else:
                route = url.split("?")[0]

            resp_body = _adapt_body(response.content,
                                    response.headers.get("content-type")) if response is not None else None

            # Обновляем статистику
            with self._lock:
                st = self._stats[route]
                st.times.append(elapsed)
                if exc is None:
                    # содеинение успешно, разбираем ответ
                    st.connection_problem_actual = False
                    st.connection_success_count += 1
                    st.last_time = time.perf_counter()
                    if self._error_words_detectors:
                        st.err_response_problem_actual = any(w in resp_body for w in self._error_words_detectors or [])
                        if st.err_response_problem_actual:
                            st.err_response_count += 1
                            st.last_err_response = str(resp_body)
                else:
                    # содеинение упало
                    st.connection_problem_actual = True
                    st.connection_fail_count += 1
                    st.last_err = str(exc)
                if response is not None:
                    st.response_statuses[str(response.status_code)] += 1
                st.logger_name = self._logger.name

            # Логирование
            extra = {
                "req": {
                    "method": method,
                    "url": url,
                    "headers": dict(req_headers) if req_headers else None,
                    "body": _adapt_body(req_body, req_headers.get("content-type") if req_headers else None),
                },
                "res": {
                    "code": response.status_code if response is not None else None,
                    "reason": response.reason if response is not None else None,
                    "url": response.url if response is not None else None,
                    "headers": dict(response.headers) if response is not None and response.headers else None,
                    "body": resp_body,
                },
                "err": str(exc) if exc else None,
                "elapsed": elapsed,
                "extra": _extra or None
            }

            self._logger.info(extra)


@bean
class LoggerServiceImpl(LoggerService):
    config_service: ConfigService
    log_compressor: LogCompressor = None

    def init(self, **kwargs):
        self._sessions: dict[str, SessionWithStats] = defaultdict(SessionWithStats)

    def get_session_stats(self):
        return {name: stats.stats for name, stats in self._sessions.items()}

    def get_logger_idle(self) -> dict[str, int]:
        """Имя логгера → мс простоя. До первой строки — мс с момента регистрации."""
        return logger_idle_ms()

    def get_simple_file_logger(self, name) -> Logger:
        logger = logging.getLogger(name)
        logger.setLevel(logging.DEBUG)  # Уровень логирования

        # Создание обработчика, который будет записывать лог-файлы
        file_handler = logging.FileHandler(
            f"{os.path.join(self.config_service.dir('logs'), name)}-{self.config_service.app_name()}.txt",
        )
        file_handler.setLevel(logging.DEBUG)

        # Создание форматтера и добавление его в обработчик
        formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(formatter)

        # Добавление обработчика в логгер
        logger.addHandler(file_handler)
        return _watch_emits(logger)

    def get_graylog_logger(self, name: str) -> Logger:
        r = logging.getLogger(name)
        if hasattr(r, "inited"):
            return r

        class ContextFilter(logging.Filter):
            def filter(self, record):
                record.request_id = str(uuid.uuid4())
                return True

        logger_settings_prefix = "loggers." + name
        props = ioc.context.properties
        r.setLevel(props.get(logger_settings_prefix + ".level", logging.INFO))
        # graylog_handler =  graypy.GELFTCPHandler('0.0.0.0', 12201)
        # graylog_handler = GelfUdpHandler(host='localhost', port=12201)
        # r.addHandler(graylog_handler)
        r.addFilter(ContextFilter())
        r.inited = True
        return _watch_emits(r)

    @singleton
    def get_logged_session(self, logger_name="outgoing-requests", url=None, route=None,
                           error_words_detectors=None, retry: Retry | int | str | None = 0) -> Session:
        logger = self.get_file_logger(f"outgoing_http_{logger_name}")
        r = SessionWithStats(f"{self.config_service.app_name()}:{logger_name}", logger, url, route,
                             error_words_detectors, retry)
        self._sessions[logger_name] = r
        return r

    def get_file_logger(self, name: str, encoding: str = "utf-8",
                        formatter=None, max_line_len: int = 3000) -> Logger:
        """JSON-логгер в ``logs/{name}-{app}.txt``. Каждые 2 часа файл уходит в ``.gz``, архивы не удаляются."""
        r = logging.getLogger(name)
        if hasattr(r, "inited"):
            return r

        logger_settings_prefix = "loggers." + name
        props = ioc.context.properties
        r.setLevel(props.get(logger_settings_prefix + ".level", logging.INFO))
        log_handler = TimedCompressedRotatingFileHandler(
            log_compressor=self.log_compressor,
            name=name,
            encoding=encoding,
            filename=f"{os.path.join(self.config_service.dir('logs'), name)}-{self.config_service.app_name()}.txt",
        )

        if not formatter:
            formatter = SimpleJsonFormatter("%(t)s %(msg)s", trim_values_len=max_line_len)
        log_handler.setFormatter(formatter)

        r.addHandler(log_handler)

        r.inited = True
        return _watch_emits(r)


def lg(logger, desc=None, action=None, alert=False):
    s = ": ".join([action, desc])
    if not isinstance(logger, logging.Logger):
        logger = logging.getLogger(str(logger))
    logger.info(s)
    print(s)
    # if alert:
    #     alerts.alert_service.send(Alert(subject=action, message=desc))


def async_log(logger, entry, tp):
    if tp == "error":
        logger.error(entry)
    else:
        logger.info(entry)


def log(_logger, _fields: list = None, _desc=None, _func=None, _action=None, _alert_on_fail: bool = False,
        _alert_on_success: bool = False, _suppress_fail: bool = False, _include_elapsed_time: bool = True,
        with_extra: bool = False):
    def log_decorator_info(func):

        @functools.wraps(func)
        def log_decorator_wrapper(self, *args, **kwargs):

            args_passed_in_function = [repr(a) for a in args]
            fields = _fields
            kwargs_passed_in_function = {k: v for k, v in kwargs.items() if (fields is None) or (k in fields)}
            e = {"args": args_passed_in_function, "kwargs": kwargs_passed_in_function}

            desc = _desc
            if callable(desc):
                desc = desc(args, kwargs)
            if len(desc or "") > 0:
                e["desc"] = desc

            if _action:
                e["action"] = _action

            logger = _logger
            if not isinstance(logger, logging.Logger):
                logger = logger_service.get_file_logger(str(logger))

            result = None
            time_before = int(round(time.time() * 1000))
            try:
                if with_extra:
                    kwargs["__logextra__"] = {}
                result = func(self, *args, **kwargs)
                e["extra"] = kwargs.get("__logextra__")
                if _include_elapsed_time:
                    e["elapsed"] = int(round(time.time() * 1000) - time_before)
                e["result"] = result
                if _alert_on_success:
                    print(e)
                    alerts.alert_service.send(Alert(subject=_action, message=e))

                async_log(logger, e, "info")

            except BaseException as ex:
                if _include_elapsed_time:
                    e["elapsed"] = int(round(time.time() * 1000) - time_before)
                e["error"] = ";".join([s.replace("\n", ";") for s in traceback.format_exception(ex)])
                async_log(logger, e, "error")
                if _alert_on_fail:
                    alerts.alert_service.handle(ex)
                if not _suppress_fail:
                    raise ex

            return result

        return log_decorator_wrapper

    if _func is None:
        return log_decorator_info
    else:
        return log_decorator_info(_func)


def field(l: dict, field, value):
    l[field] = value


def action(l: dict, action):
    field(l, "action", action)


def args(l: dict, args):
    field(l, "args", args)


def subject(l: dict, subject):
    field(l, "subject", subject)


def result(l: dict, result):
    field(l, "result", result)


def ignore(l):
    field(l, "ignored", True)


def log_dict(l: dict, lg: Logger):
    if not l.get("ignored"):
        if l.get("err"):
            lg.error(l)
        else:
            lg.info(l)


def err(l: dict, e):
    field(l, "err", traceback.format_exception(e))
