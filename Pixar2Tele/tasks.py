import re
import os
import time
import pytz
import logging
import tomlkit
import schedule
import threading

from math import ceil
from html import escape
from threading import Event
from telebot import TeleBot, types
from telebot.types import Message, CallbackQuery

from .syncher import Syncher
from .models import validateArtworkDict
from .utils import autoRetry, logIfError, PixivAuthError



class Tasks:
    '''
    任务调度与 Telegram 手动交互管理。元数据结构见 `Pixar2Tele.models.ArtworkMeta`。
    '''
    def __init__(
            self,
            bot: TeleBot,
            custom_api_server_url: str,
            allowed_telegram_users: list[str | int],
            pixiv_user_id: int,
            channel_id: int,
            group_id: int,
            dustbin_id: int,
            metadata_file_path: str = None,
            records_file_path: str = None,
            err404_cover_file_path: str = './pixiv404.png',
            save_path: str = './我的Pixiv公开收藏夹',
            temp_path: str = './temp',
            headers: dict = None,
            proxies: str | dict = None,
            timezone: str = "Asia/Shanghai",
            database_file_path: str = None,
            telegram_proxy: str | dict = None,
            sync_day: str = "monday",
            sync_time: str = "09:30",
            cleanup_time: str = "09:00",
            cleanup_keep_seconds: float | int = 86400,
        ):
        self.bot = bot

        self.DUSTBIN_ID = dustbin_id
        self.CHANNEL_ID = channel_id
        self.GROUP_ID = group_id
        self.SAVE_PATH = save_path
        self.ALLOWED_TELEGRAM_USERS = allowed_telegram_users

        self.Syncher = Syncher(
            bot = bot,
            custom_api_server_url = custom_api_server_url,
            pixiv_user_id = pixiv_user_id,
            channel_id = channel_id,
            group_id = group_id,
            dustbin_id = dustbin_id,
            metadata_file_path = metadata_file_path,
            records_file_path = records_file_path,
            err404_cover_file_path = err404_cover_file_path,
            save_path = save_path,
            temp_path = temp_path,
            headers = headers,
            proxies = proxies,
            database_file_path = database_file_path,
            telegram_proxy = telegram_proxy,
        )
        self.Pixiv = self.Syncher.Pixiv
        self.Teleg = self.Syncher.Teleg
        
        # 任务事件终止标志
        self.event_stop_triggered_synchronizing = threading.Event()
        self.event_stop_scheduled_tasks = threading.Event()
        self.event_stop_manual_tasks = threading.Event()

        # 并发锁：sync_lock 互斥定时/触发同步任务；manual_lock 保护手动任务状态
        self.sync_lock = threading.Lock()
        self.manual_lock = threading.RLock()

        # 设置并启动定时任务：包括定时同步任务和定时清理任务
        tz = pytz.timezone(timezone)
        valid_weekdays = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
        sync_day_key = (sync_day or 'monday').strip().lower()
        if sync_day_key in ('daily', 'day'):
            schedule.every().day.at(sync_time, tz).do(self.syncOnSchedule, allowed_telegram_users)
        elif sync_day_key in valid_weekdays:
            getattr(schedule.every(), sync_day_key).at(sync_time, tz).do(
                self.syncOnSchedule, allowed_telegram_users)
        else:
            raise ValueError(f"无效的定时同步周期 syncDay：{sync_day}，应为 monday~sunday 或 daily。")
        schedule.every().day.at(cleanup_time, tz).do(
            self.removeOutDatedFiles, self.SAVE_PATH, cleanup_keep_seconds)
        self.thread_scheduled_tasks = threading.Thread(
            target=self.runSchedule, args=(self.event_stop_scheduled_tasks,))
        self.thread_scheduled_tasks.start()
        
        # 设置触发同步任务
        self.thread_triggered_synchronizing = threading.Thread(
            target=self.syncByTriggered, args=([],))

        # 防止两个手动任务同时进行
        self.manual_artwork_info = None
        self.manual_task_mode = None
        # 一次性注册手动任务的内联按钮回调，避免重复注册
        self.registerManualCallbacks()
        
        # 日志
        self.logger = logging.getLogger('Pixar2Tele')
    

    def startScheduledTasks(self):
        # 停止定时任务
        self.event_stop_scheduled_tasks.set()
        if self.thread_scheduled_tasks.is_alive():
            self.thread_scheduled_tasks.join()
        self.event_stop_scheduled_tasks.clear()
        # 启动定时任务
        self.thread_scheduled_tasks = threading.Thread(
            target=self.runSchedule, 
            args=(self.event_stop_scheduled_tasks,),
        )
        self.thread_scheduled_tasks.start()
    

    def startTriggeredSync(self, feedback_chat_ids: list[int|str], full: bool = False):
        # 停止所有任务
        self.stopAllTasks()
        # 启动触发同步任务（默认增量快扫，full=True 时执行全量同步）
        self.thread_triggered_synchronizing = threading.Thread(
            target=self.syncByTriggered, args=(feedback_chat_ids, full))
        self.thread_triggered_synchronizing.start()
        # 恢复定时任务
        self.startScheduledTasks()
    
    
    def runSchedule(self, stop_event: threading.Event):
        while not stop_event.is_set():
            schedule.run_pending() # 检查是否到了任务的预定开始执行时期
            time.sleep(1)
    

    def syncOnSchedule(self, feedback_chat_ids: list[int|str]):
        # 使用互斥锁防止与触发同步任务冲突
        if not self.sync_lock.acquire(blocking=False):
            for chat_id in feedback_chat_ids:
                autoRetry(self.bot.send_message)(
                    chat_id, '已取消本次同步任务，因为当前已有同步任务正在运行。')
            return False
        # 开始同步（每周定时任务保持全量同步与全库 404 巡检）
        try:
            self.logger.info("[定时同步] 启动定时全量同步任务。")
            logIfError(self.logger, self.syncTask)(
                self.event_stop_scheduled_tasks, feedback_chat_ids, True)
            self.logger.info("[定时同步] 定时全量同步任务完成。")
        finally: self.sync_lock.release()
    

    def removeOutDatedFiles(self, dir: str, time2live: float, stop_event: Event = None):
        with self.manual_lock:
            has_manual_task = (self.manual_artwork_info is not None)
        if self.sync_lock.locked() or has_manual_task:
            self.logger.info("[清理过期文件] 当前有同步或手动任务正在运行，跳过本次清理。")
            return
        if not os.path.exists(dir):
            self.logger.info(f"[清理过期文件] 目录 \"{dir}\" 不存在，跳过清理。")
            return
        self.logger.info(f"[清理过期文件] 正在清理目录 \"{dir}\" 下修改时间大于 {time2live}s 的文件。")
        now = time.time()
        out_dated_time = now - time2live
        # 遍历文件夹中的所有文件
        for filename in os.listdir(dir):
            file_path = os.path.join(dir, filename)
            if stop_event and stop_event.is_set(): return
            # 判断是否是文件（排除子文件夹）
            if os.path.isfile(file_path):
                # 获取文件的最后修改时间
                file_mtime = os.path.getmtime(file_path)
                # 如果文件修改时间早于过期时间，则删除
                if file_mtime < out_dated_time: os.remove(file_path)
        self.logger.info(f"[清理过期文件] 目录 \"{dir}\" 清理完成。")
    

    def syncByTriggered(self, feedback_chat_ids: list[int|str], full: bool = False):
        if not self.sync_lock.acquire(blocking=False):
            for chat_id in feedback_chat_ids:
                autoRetry(self.bot.send_message)(
                    chat_id, '当前已有同步任务正在运行，请稍后再试。')
            return False
        mode_str = '全量' if full else '增量'
        try:
            self.logger.info(f"[触发式同步] 启动触发式{mode_str}同步任务。")
            logIfError(self.logger, self.syncTask)(
                self.event_stop_triggered_synchronizing, feedback_chat_ids, full)
            self.logger.info(f"[触发式同步] 触发式{mode_str}同步任务完成。")
        finally: self.sync_lock.release()
    

    def notifyAuthFailure(self, chat_ids: list[int|str], err: Exception):
        target_ids = list(dict.fromkeys(chat_ids if chat_ids else self.ALLOWED_TELEGRAM_USERS))
        alert_text = (
            "⚠️ <b>Pixiv Cookie 可能已过期或失效</b>\n"
            f"详情：<code>{escape(str(err))}</code>\n"
            "请重新获取浏览器 Cookie（含 <code>PHPSESSID</code>）并更新 <code>config.toml</code> 后重启服务。"
        )
        for chat_id in target_ids:
            try: autoRetry(self.bot.send_message)(chat_id, alert_text, parse_mode='HTML')
            except Exception as send_err:
                self.logger.error(f"[Pixiv认证失败] 向 tg://user?id={chat_id} 发送提醒失败：{send_err}")


    def syncTask(self, stop_event: Event, feedback_chat_ids: list[int|str], full: bool = True):
        try:
            num_collections = self.Pixiv.countCollection()
            if full:
                # 确定步长，通过步长控制步数为50步左右，如果50步不能完成，则最大步长为50
                pace = max(min(ceil(num_collections / 50), 50), 1)
                feedback_text, feedback_messages = self.Syncher.autoSync(
                    feedback_chat_ids = feedback_chat_ids, stop_event = stop_event,
                    start_offset = 0, end_offset = num_collections, pace = pace,
                )
            else:
                feedback_text, feedback_messages = self.Syncher.incrementalSync(
                    feedback_chat_ids = feedback_chat_ids, stop_event = stop_event,
                    total_count = num_collections, pace = 48, stop_threshold = 20,
                )
        except PixivAuthError as e:
            self.logger.error(f"[Pixiv认证失败] {e}")
            self.notifyAuthFailure(feedback_chat_ids, e)
            return
        # 完成同步
        for msg in feedback_messages:
            autoRetry(self.bot.edit_message_text)(
                text = f'{feedback_text}\n同步结束。', parse_mode='HTML',
                chat_id = msg.chat.id, message_id = msg.id,
            )
        return
    

    def stopAllTasks(self, chat_id: int | str = None):
        self.event_stop_scheduled_tasks.set()
        self.event_stop_triggered_synchronizing.set()
        self.event_stop_manual_tasks.set()
        if self.thread_scheduled_tasks.is_alive():
            self.thread_scheduled_tasks.join()
        if self.thread_triggered_synchronizing.is_alive():
            self.thread_triggered_synchronizing.join()
        self.event_stop_scheduled_tasks.clear()
        self.event_stop_triggered_synchronizing.clear()
        self.event_stop_manual_tasks.clear()
        # 清理手动任务状态与等待中的步骤处理器
        with self.manual_lock:
            self.manual_artwork_info = None
            self.manual_task_mode = None
        chat_ids = set(self.ALLOWED_TELEGRAM_USERS)
        if chat_id is not None: chat_ids.add(chat_id)
        for cid in chat_ids: self.bot.clear_step_handler_by_chat_id(cid)


    def registerManualCallbacks(self):
        self.bot.callback_query_handler(func=lambda call: call.data == "completeInput")(self.completeInput)
        self.bot.callback_query_handler(func=lambda call: call.data == "cancelInput")(self.cancelInput)
        self.bot.callback_query_handler(func=lambda call: call.data == "goOnInput")(self.goOnInput)
        self.bot.callback_query_handler(func=lambda call: call.data == "completeModification")(self.completeModification)
        self.bot.callback_query_handler(func=lambda call: call.data == "cancelModification")(self.cancelModification)
        self.bot.callback_query_handler(func=lambda call: call.data == "goOnModification")(self.goOnModification)


    def finishProcessingPagesMarkup(self, suffix: str):
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("✅ 完成", callback_data=f"complete{suffix}"))
        markup.add(types.InlineKeyboardButton("❌ 取消", callback_data=f"cancel{suffix}"))
        markup.add(types.InlineKeyboardButton("➡️ 继续", callback_data=f"goOn{suffix}"))
        return markup


    def checkManualCallbackAccess(self, call: CallbackQuery, expected_mode: str) -> bool:
        if int(call.from_user.id) not in self.ALLOWED_TELEGRAM_USERS:
            autoRetry(self.bot.answer_callback_query)(call.id, "你没有权限使用这个机器人。")
            return False
        with self.manual_lock:
            is_valid = (self.manual_artwork_info is not None and self.manual_task_mode == expected_mode)
        if not is_valid:
            autoRetry(self.bot.answer_callback_query)(call.id, "当前没有进行中的手动任务。")
            return False
        autoRetry(self.bot.answer_callback_query)(call.id)
        return True


    def completeInput(self, call: CallbackQuery):
        if not self.checkManualCallbackAccess(call, 'input'): return
        with self.manual_lock:
            artwork_info = self.manual_artwork_info
            self.manual_artwork_info = None
            self.manual_task_mode = None
        if artwork_info is None: return
        status = self.Syncher.manuallyInputArtwork(artwork_info)
        if status:
            autoRetry(self.bot.edit_message_text)(
                "✅ 已成功手动输入作品。", call.message.chat.id, call.message.id)
        else:
            autoRetry(self.bot.edit_message_text)(
                "❌ 手动输入作品失败（作品可能已存在）。", call.message.chat.id, call.message.id)


    def cancelInput(self, call: CallbackQuery):
        if not self.checkManualCallbackAccess(call, 'input'): return
        with self.manual_lock:
            self.manual_artwork_info = None
            self.manual_task_mode = None
        self.bot.clear_step_handler_by_chat_id(call.message.chat.id)
        autoRetry(self.bot.edit_message_text)(
            "❌ 已取消此次作品输入。", call.message.chat.id, call.message.id)


    def goOnInput(self, call: CallbackQuery):
        if not self.checkManualCallbackAccess(call, 'input'): return
        with self.manual_lock:
            pages_len = len(self.manual_artwork_info.get('pages', [])) if self.manual_artwork_info else 0
        part_no_str = re.search(r'p(\d+)', call.message.text)
        part_no = part_no_str.group(1) if part_no_str else pages_len
        autoRetry(self.bot.edit_message_text)(f"➡️ 继续上传作品原图p{part_no}：", 
            call.message.chat.id, call.message.id)
        self.bot.register_next_step_handler(call.message, self.processInputPages)


    def processInputPages(self, message: Message):
        with self.manual_lock:
            if self.manual_artwork_info is None or self.manual_task_mode != 'input': return
            if message.text and message.text.strip() == '/cancel':
                self.manual_artwork_info = None
                self.manual_task_mode = None
                autoRetry(self.bot.send_message)(message.chat.id, "✅ 已取消当前手动输入任务。")
                return
            artwork_id = self.manual_artwork_info['id']
            part_no = len(self.manual_artwork_info['pages'])
            version = self.manual_artwork_info['version']
            illust_type = self.manual_artwork_info['illustType']

        try:
            if illust_type == 2:
                file_stem = f"{artwork_id}_v{version}"
            else: file_stem = f"{artwork_id}_p{part_no}_v{version}"
            file_name = self.Teleg.downloadFile(message, self.SAVE_PATH, file_stem)
        except Exception as e:
            self.logger.error(f"[手动输入作品] 原图下载失败：{artwork_id}_p{part_no}")
            autoRetry(self.bot.send_message)(message.chat.id, "❗原图下载失败，此次输入取消。")
            with self.manual_lock:
                self.manual_artwork_info = None
                self.manual_task_mode = None
            raise e
        
        with self.manual_lock:
            if self.manual_artwork_info is None or self.manual_task_mode != 'input': return
            self.manual_artwork_info['pages'].append(file_name)
            next_part_no = len(self.manual_artwork_info['pages'])
        autoRetry(self.bot.send_message)(chat_id = message.chat.id, 
            reply_markup = self.finishProcessingPagesMarkup("Input"), parse_mode = 'HTML',
            text = f"<code>pages</code> 点击「➡️ 继续」后上传作品原图p{next_part_no}：")


    def completeModification(self, call: CallbackQuery):
        if not self.checkManualCallbackAccess(call, 'modify'): return
        with self.manual_lock:
            artwork_info = self.manual_artwork_info
            self.manual_artwork_info = None
            self.manual_task_mode = None
        if artwork_info is None: return
        status = self.Syncher.manuallyModifyArtwork(artwork_info)
        if status:
            autoRetry(self.bot.edit_message_text)(
                "✅ 已成功手动修改作品。", call.message.chat.id, call.message.id)
        else:
            autoRetry(self.bot.edit_message_text)(
                "❌ 手动修改作品失败（作品可能不存在）。", call.message.chat.id, call.message.id)


    def cancelModification(self, call: CallbackQuery):
        if not self.checkManualCallbackAccess(call, 'modify'): return
        with self.manual_lock:
            self.manual_artwork_info = None
            self.manual_task_mode = None
        self.bot.clear_step_handler_by_chat_id(call.message.chat.id)
        autoRetry(self.bot.edit_message_text)(
            "❌ 已取消此次元数据修改。", call.message.chat.id, call.message.id)


    def goOnModification(self, call: CallbackQuery):
        if not self.checkManualCallbackAccess(call, 'modify'): return
        with self.manual_lock:
            pages_len = len(self.manual_artwork_info.get('pages', [])) if self.manual_artwork_info else 0
        part_no_str = re.search(r'p(\d+)', call.message.text)
        part_no = part_no_str.group(1) if part_no_str else pages_len
        autoRetry(self.bot.edit_message_text)(f"➡️ 继续上传作品原图p{part_no}：", 
            call.message.chat.id, call.message.id)
        self.bot.register_next_step_handler(call.message, self.processModifyPages)


    def processModifyPages(self, message: Message):
        with self.manual_lock:
            if self.manual_artwork_info is None or self.manual_task_mode != 'modify': return
            if message.text and message.text.strip() == '/cancel':
                self.manual_artwork_info = None
                self.manual_task_mode = None
                autoRetry(self.bot.send_message)(message.chat.id, "✅ 已取消当前手动修改任务。")
                return
            artwork_id = self.manual_artwork_info['id']
            if 'pages' not in self.manual_artwork_info: self.manual_artwork_info['pages'] = []
            part_no = len(self.manual_artwork_info['pages'])
            if 'version' not in self.manual_artwork_info:
                autoRetry(self.bot.send_message)(chat_id = message.chat.id, parse_mode = 'HTML',
                    text = "❗<code>version</code> 缺失，无法上传原图，作品修改失败。")
                self.manual_artwork_info = None
                self.manual_task_mode = None
                return
            else: version = self.manual_artwork_info['version']
            if 'illustType' not in self.manual_artwork_info:
                autoRetry(self.bot.send_message)(chat_id = message.chat.id, parse_mode = 'HTML',
                    text = "❗<code>illustType</code> 缺失，无法上传原图，作品修改失败。")
                self.manual_artwork_info = None
                self.manual_task_mode = None
                return
            else: is_gif = (self.manual_artwork_info['illustType'] == 2)

        try:
            file_name = self.Teleg.downloadFile(message, self.SAVE_PATH,
                f"{artwork_id}_v{version}" if is_gif else f"{artwork_id}_p{part_no}_v{version}")
        except Exception as e:
            self.logger.error(f"[手动修改作品] 原图下载失败：{artwork_id}_p{part_no}")
            autoRetry(self.bot.send_message)(message.chat.id, "❗原图下载失败，此次修改取消。")
            with self.manual_lock:
                self.manual_artwork_info = None
                self.manual_task_mode = None
            raise e
        
        with self.manual_lock:
            if self.manual_artwork_info is None or self.manual_task_mode != 'modify': return
            self.manual_artwork_info['pages'].append(file_name)
            next_part_no = len(self.manual_artwork_info['pages'])
        autoRetry(self.bot.send_message)(chat_id = message.chat.id, 
            reply_markup = self.finishProcessingPagesMarkup("Modification"), parse_mode = 'HTML',
            text = f"<code>pages</code> 点击「➡️ 继续」后上传作品原图p{next_part_no}：")
        

    def manuallyInputArtwork(self, message: Message):
        '''手动输入作品。字段说明见 `Pixar2Tele.models.ArtworkMeta`。'''
        def processMeta(message: Message):
            with self.manual_lock:
                if self.manual_artwork_info is None or self.manual_task_mode != 'input': return
            try: info = dict(tomlkit.loads(message.text))
            except Exception as e:
                self.logger.warning(f"[手动输入作品] 元数据无法解析为 Toml 格式：\n{message.text}\n报错：{e}")
                autoRetry(self.bot.send_message)(chat_id=message.chat.id, parse_mode='HTML',
                    text="❗元数据不是 Toml 格式，作品输入取消。")
                with self.manual_lock:
                    self.manual_artwork_info = None
                    self.manual_task_mode = None
                return

            validated, error_key = validateArtworkDict(info, require_all=True)
            if error_key is not None:
                autoRetry(self.bot.send_message)(chat_id=message.chat.id, parse_mode='HTML',
                    text=f"❗<code>{error_key}</code> 有误或缺失，作品输入失败。")
                with self.manual_lock:
                    self.manual_artwork_info = None
                    self.manual_task_mode = None
                return

            if self.Syncher.isArtworkRecorded(validated['id']):
                autoRetry(self.bot.send_message)(message.chat.id, "❌ 已有相同 id 的作品存在。")
                with self.manual_lock:
                    self.manual_artwork_info = None
                    self.manual_task_mode = None
                return

            with self.manual_lock:
                if self.manual_artwork_info is None or self.manual_task_mode != 'input': return
                self.manual_artwork_info = validated
                self.manual_artwork_info['pages'] = []
            autoRetry(self.bot.send_message)(chat_id = message.chat.id, 
                reply_markup = self.finishProcessingPagesMarkup("Input"), parse_mode = 'HTML',
                text = f"<code>pages</code> 点击「➡️ 继续」后上传作品原图p0：")
        
        with self.manual_lock:
            if self.manual_artwork_info is not None:
                autoRetry(self.bot.send_message)(message.chat.id, "当前有其他手动任务，请稍后再试。")
                return
            self.manual_artwork_info = dict()
            self.manual_task_mode = 'input'
        autoRetry(self.bot.send_message)(
            chat_id=message.chat.id, parse_mode='Markdown',
            text="请按 Toml 格式输入下面各项元数据（任何一项都不能省略）：" +\
            "\n```\nid: str = $pixiv_artwork_id\nillustType: int = 0:插画 | 1:漫画 | 2:动图" +\
            "\ntitle: str\ntags: list[str]\ncreateDate: str = %Y-%m-%dT%H:%M:%S+09:00" +\
            "\nupdateDate: str = %Y-%m-%dT%H:%M:%S+09:00\nauthorScreenName: str\nauthorUserId: str" +\
            "\nbookmarkTags: list[str]\nversion: int = $自定义的整数\nexistence: bool```" +\
            "\n输入任意非 Toml 文本可取消本次输入。",
        )
        self.bot.register_next_step_handler(message, processMeta)
    

    def manuallyModifyArtwork(self, message: Message):
        '''手动修改作品。字段说明见 `Pixar2Tele.models.ArtworkMeta`。'''
        def processMeta(message: Message):
            with self.manual_lock:
                if self.manual_artwork_info is None or self.manual_task_mode != 'modify': return
            try: info = dict(tomlkit.loads(message.text))
            except Exception as e:
                self.logger.warning(f"[手动修改作品] 元数据无法解析为 Toml 格式：\n{message.text}\n报错：{e}")
                autoRetry(self.bot.send_message)(chat_id=message.chat.id, parse_mode='HTML',
                    text="❗元数据不是 Toml 格式，作品修改取消。")
                with self.manual_lock:
                    self.manual_artwork_info = None
                    self.manual_task_mode = None
                return

            validated, error_key = validateArtworkDict(info, require_all=False)
            if error_key is not None:
                autoRetry(self.bot.send_message)(chat_id=message.chat.id, parse_mode='HTML',
                    text=f"❗<code>{error_key}</code> 有误或缺失，作品修改失败。")
                with self.manual_lock:
                    self.manual_artwork_info = None
                    self.manual_task_mode = None
                return

            if not self.Syncher.isArtworkRecorded(validated['id']):
                autoRetry(self.bot.send_message)(message.chat.id, "❌ 该作品未记录，无法修改。")
                with self.manual_lock:
                    self.manual_artwork_info = None
                    self.manual_task_mode = None
                return

            with self.manual_lock:
                if self.manual_artwork_info is None or self.manual_task_mode != 'modify': return
                self.manual_artwork_info = validated
            autoRetry(self.bot.send_message)(chat_id = message.chat.id, 
                reply_markup = self.finishProcessingPagesMarkup("Modification"), parse_mode = 'HTML',
                text = f"<code>pages</code> 点击「➡️ 继续」后上传作品原图p0：")
        
        with self.manual_lock:
            if self.manual_artwork_info is not None:
                autoRetry(self.bot.send_message)(message.chat.id, "当前有其他手动任务，请稍后再试。")
                return
            self.manual_artwork_info = dict()
            self.manual_task_mode = 'modify'
        autoRetry(self.bot.send_message)(
            chat_id=message.chat.id, parse_mode='Markdown',
            text="请按 Toml 格式输入下面各项元数据" +\
            "（除 `id` 不能省略外，其他都可以省略；如果要上传新的原图，`illustType` 和 `version` 也不能省略）：" +\
            "\n```\nid: str = $pixiv_artwork_id\nillustType: int = 0:插画 | 1:漫画 | 2:动图" +\
            "\ntitle: str\ntags: list[str]\ncreateDate: str = %Y-%m-%dT%H:%M:%S+09:00" +\
            "\nupdateDate: str = %Y-%m-%dT%H:%M:%S+09:00\nauthorScreenName: str\nauthorUserId: str" +\
            "\nbookmarkTags: list[str]\nversion: int = $自定义的整数\nexistence: bool```" +\
            "\n输入任意非 Toml 文本可取消本次修改。",
        )
        self.bot.register_next_step_handler(message, processMeta)







