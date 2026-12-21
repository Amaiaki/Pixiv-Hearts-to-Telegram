import os
import time
import pytz
import logging
import telebot
import traceback

from datetime import datetime
from typing import Callable
from logging.handlers import RotatingFileHandler



# 消息报错
class MessageNotFound(Exception):
    '''找不到指定消息'''
class MessageSendingFailed(Exception):
    '''消息发送失败'''
class PixivAuthError(Exception):
    '''Pixiv 认证失败或 Cookie 已过期'''



def normalizeProxies(proxy_cfg: str | dict | None) -> dict | None:
    '''
    将配置中的代理标准化为 `requests` / `telebot` 可用的字典格式。
    支持留空/`None`、单字符串 URL（自动应用于 http/https）或字典形式。
    '''
    if not proxy_cfg: return None
    if isinstance(proxy_cfg, str):
        url = proxy_cfg.strip()
        return {'http': url, 'https': url} if url else None
    if isinstance(proxy_cfg, dict):
        cleaned = {str(k): str(v).strip() for k, v in proxy_cfg.items() if isinstance(v, str) and v.strip()}
        return cleaned if cleaned else None
    raise ValueError(f"不支持的代理配置类型：{type(proxy_cfg).__name__}")



def autoRetry(
    func: Callable,
    max_tries: int = 5,
    base_delay: float | int = 1,
    backoff_factor: float = 2.0,
):
    '''自动重试装饰器，支持指数退避、Telegram 429 限流等待与不可恢复错误快速失败。'''
    def decorator(*args, **kwargs):
        logger = logging.getLogger('Pixar2Tele')
        err = Exception()
        delay = base_delay
        for attempt in range(max_tries):
            try:
                feedback = func(*args, **kwargs)
                return feedback
            except PixivAuthError:
                # Pixiv 认证/Cookie 失效无法通过重试恢复，直接抛出
                raise
            except Exception as e:
                err = e
                error_code = getattr(e, 'error_code', None)
                # 不可恢复的 Telegram 4xx 客户端错误（除 429 限流外）直接失败，避免无意义重试
                if isinstance(error_code, int) and 400 <= error_code < 500 and error_code != 429:
                    raise err
                if attempt < max_tries - 1:
                    wait_time = delay
                    # Telegram 429 限流：按响应中的 retry_after 精准等待
                    if error_code == 429:
                        result_json = getattr(e, 'result_json', None) or dict()
                        retry_after = result_json.get('parameters', dict()).get('retry_after')
                        if isinstance(retry_after, (int, float)) and retry_after > 0:
                            wait_time = retry_after + 1
                            logger.warning(f"[限流等待] Telegram 返回 429，等待 {wait_time}s 后重试。")
                    time.sleep(wait_time)
                    delay *= backoff_factor
        raise err
    return decorator



class P2TLogging:
    def __init__(
            self,
            formatter: logging.Formatter = None,
            log_file_path: str = None,
            timezone = 'Asia/Shanghai',
            max_bytes = 64 * 1024,
            backup_count = 5,
        ):
        self.logger_name = 'Pixar2Tele'
        self.logger = logging.getLogger(self.logger_name)

        # 首先关闭并移除所有 handlers，包括 telebot 的，确保设置统一
        for handler in self.logger.handlers[:]:  # 使用切片复制，避免迭代时修改原列表
            handler.close()
            self.logger.removeHandler(handler)
        telebot.logger.handlers.clear()
        
        # 设置日志级别
        self.logger.setLevel(logging.INFO)
        
        # 设置日志格式
        if formatter is None:
            formatter = self.CustomTZFormatter(
                timezone = timezone,
                fmt = '[%(asctime)s][%(levelname)s][%(name)s] %(message)s',
                datefmt = "%Y-%m-%d %H:%M:%S %z",
            )
        
        # 控制台输出
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        self.logger.addHandler(console_handler)
        telebot.logger.addHandler(console_handler)

        # 文件输出
        if log_file_path:
            log_file_path = os.path.abspath(log_file_path)
            log_dir = os.path.dirname(log_file_path)
            os.makedirs(log_dir, exist_ok=True)
            
            file_handler = RotatingFileHandler(
                log_file_path,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding='utf-8',
            )
            file_handler.setFormatter(formatter)

            self.logger.addHandler(file_handler)
            telebot.logger.addHandler(file_handler)
    

    class CustomTZFormatter(logging.Formatter):
        def __init__(self, timezone = 'Asia/Shanghai', *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.timezone = timezone
        def formatTime(self, record, datefmt=None):
            tz = pytz.timezone(self.timezone)
            dt = datetime.fromtimestamp(record.created, tz)
            if datefmt: return dt.strftime(datefmt)
            else: return dt.isoformat()
    

    class KeywordFilter(logging.Filter):
        def __init__(self, exclude_keywords: list[str], name = "",):
            super().__init__(name)
            self.EXCLUDE_KEYWORDS = exclude_keywords
        def filter(self, record):
            return not any(kw in record.getMessage() for kw in self.EXCLUDE_KEYWORDS)


    def filterKeywords(self, exclude_keywords: list[str], target_loggers: list[str] = None):
        log_filter_instance = self.KeywordFilter(exclude_keywords)
        # 仅过滤指定的 logger（如仅屏蔽 TeleBot 的轮询超时噪声）
        if target_loggers is not None:
            for logger_name in target_loggers:
                logging.getLogger(logger_name).addFilter(log_filter_instance)
            return
        # 未指定时兼容旧行为：处理 root logger 与所有已创建的 logger
        root_logger = logging.getLogger()
        root_logger.addFilter(log_filter_instance)
        for logger_name in logging.root.manager.loggerDict:
            logger = logging.getLogger(logger_name)
            logger.addFilter(log_filter_instance)
    

    def getLogger(self):
        return logging.getLogger(self.logger_name)



def logIfError(logger: logging.Logger, func: Callable):
    '''将func的报错输出到日志'''
    def decorator(*args, **kwargs):
        try:
            feedback = func(*args, **kwargs)
            return feedback
        except Exception as e:
            logger.error(str(e))
            logger.error(f'\n{traceback.format_exc()}')
            time.sleep(3)
    return decorator


