# 把 Pixiv 收藏同步到 TG 频道
#
# Usage: nohup python -u px2tg_main.py > /dev/null 2>&1 &

import tomlkit

from telebot.types import Message
from telebot import TeleBot

from Pixar2Tele import Tasks, P2TLogging, autoRetry



# 读取配置信息
with open('config.toml', 'rt', encoding='utf-8') as f:
    config: dict = tomlkit.load(f)
    # 时区
    timezone = config['timezone']
    # 创建 Bot 对象
    bot = TeleBot(config['telegram']['botToken'])
    # 有权限使用机器人的用户
    ALLOWED_TELEGRAM_USERS = config['telegram']['allowedUsers']
    # 日志配置
    p2t_logging = P2TLogging(
        log_file_path = config['logFile'],
        timezone = timezone,
    )
    # 设置任务，并初始化
    paths_cfg: dict = config['paths']
    schedule_cfg: dict = config.get('schedule', dict())
    pixiv_proxy = config['pixiv'].get('proxy') or config['pixiv'].get('proxies')
    telegram_proxy = config['telegram'].get('proxy') or config['telegram'].get('proxies')
    tasks = Tasks(
        bot = bot,
        custom_api_server_url = config['telegram'].get('customApiServerURL'),
        allowed_telegram_users = config['telegram']['allowedUsers'],
        pixiv_user_id = config['pixiv']['userID'],
        channel_id = config['telegram']['archiveChatIDs']['channel'],
        group_id = config['telegram']['archiveChatIDs']['group'],
        dustbin_id = config['telegram']['archiveChatIDs']['dustbin'],
        database_file_path = paths_cfg.get('databaseFile'),
        metadata_file_path = paths_cfg.get('metadataFile'),
        records_file_path = paths_cfg.get('recordsFile'),
        err404_cover_file_path = paths_cfg['err404Picture'],
        save_path = paths_cfg['artworkSave'],
        temp_path = './temp',
        headers = config['pixiv']['headers'],
        proxies = pixiv_proxy,
        timezone = timezone,
        telegram_proxy = telegram_proxy,
        sync_day = schedule_cfg.get('syncDay', 'monday'),
        sync_time = schedule_cfg.get('syncTime', '09:30'),
        cleanup_time = schedule_cfg.get('cleanupTime', '09:00'),
        cleanup_keep_seconds = schedule_cfg.get('cleanupKeepSeconds', 86400),
    )


logger = p2t_logging.getLogger()

# 仅过滤 TeleBot 轮询时的瞬时网络超时噪声，不再吞掉 ApiTelegramException 等真实错误
p2t_logging.filterKeywords(
    exclude_keywords=[
        'TimeoutError',
        'urllib3.exceptions.ReadTimeoutError',
        'requests.exceptions.ReadTimeout',
        'requests.exceptions.ConnectionError',
    ],
    target_loggers=['TeleBot'],
)


@bot.message_handler(commands=['start'], 
    func=lambda msg: int(msg.from_user.id) in ALLOWED_TELEGRAM_USERS)
def showHelpInfo(message:Message):
    logger.info("[用法提示] 请求来自：tg://user?id=%d", message.chat.id)
    autoRetry(bot.send_message)(message.chat.id, parse_mode='HTML',
        text="<code>/start</code>\n<blockquote>开启对话，查看命令用法。</blockquote>\n" +\
            "<code>/sync</code> / <code>/sync full</code>\n<blockquote>命令式同步 Pixiv 收藏夹（默认增量快扫，加 <code>full</code> 为全量同步与 404 巡检）。</blockquote>" +\
            "<code>/input</code>\n<blockquote>手动输入作品。</blockquote>" +\
            "<code>/modify</code>\n<blockquote>手动修改作品。</blockquote>" +\
            "<code>/cancel</code>\n<blockquote>取消所有当前任务。</blockquote>",
    )


@bot.message_handler(commands=['sync'], 
    func=lambda msg: int(msg.from_user.id) in ALLOWED_TELEGRAM_USERS)
def syncByTriggered(message: Message):
    '''触发式/命令式同步Pixiv收藏夹：默认增量快扫，`/sync full` 为全量同步。'''
    args = (message.text or '').split()[1:]
    if not args: full = False
    elif args[0].lower() == 'full': full = True
    else:
        autoRetry(bot.send_message)(message.chat.id, parse_mode='HTML',
            text="用法：<code>/sync</code>（增量快扫）或 <code>/sync full</code>（全量同步）。")
        return
    mode_str = '全量' if full else '增量'
    logger.info("[触发式同步] 请求来自：tg://user?id=%d（模式：%s）", message.chat.id, mode_str)
    tasks.startTriggeredSync(feedback_chat_ids=[message.chat.id], full=full)


@bot.message_handler(commands=['input'], 
    func=lambda msg: int(msg.from_user.id) in ALLOWED_TELEGRAM_USERS)
def manuallyInputArtwork(message: Message):
    logger.info("[手动输入作品] 请求来自：tg://user?id=%d", message.chat.id)
    tasks.manuallyInputArtwork(message)


@bot.message_handler(commands=['modify'], 
    func=lambda msg: int(msg.from_user.id) in ALLOWED_TELEGRAM_USERS)
def manuallyModifyArtwork(message: Message):
    logger.info("[手动修改作品] 请求来自：tg://user?id=%d", message.chat.id)
    tasks.manuallyModifyArtwork(message)


@bot.message_handler(commands=['cancel'], 
    func=lambda msg: int(msg.from_user.id) in ALLOWED_TELEGRAM_USERS)
def cancelAllTasks(message: Message):
    logger.info("[取消当前所有任务] 请求来自：tg://user?id=%d", message.chat.id)
    tasks.stopAllTasks(chat_id=message.chat.id)
    tasks.startScheduledTasks()
    autoRetry(bot.send_message)(message.chat.id, "✅ 已取消当前所有任务。")


@bot.message_handler(commands=['start', 'sync', 'input', 'modify', 'cancel'], 
    func=lambda msg: int(msg.from_user.id) not in ALLOWED_TELEGRAM_USERS)
def handleRestrictedMessage(message:Message):
    bot.send_message(message.chat.id, "你没有权限使用这个机器人。")
    logger.warning("[禁止访客] 已禁止无权限访问者: tg://user?id=%d", message.chat.id)


logger.info("启动 Bot: Pixiv Hearts to Telegram")
bot.infinity_polling()


