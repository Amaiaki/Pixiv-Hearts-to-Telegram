import os
import copy
import time
import logging
import threading

from html import escape
from threading import Event
from datetime import datetime
from telebot import TeleBot
from telebot.types import Message

from .pixiv import PixivTools
from .storage import ArtworkStorage
from .telegram import TelegramTools
from .utils import autoRetry, MessageSendingFailed, PixivAuthError



class Syncher:
    '''
    作品同步引擎，元数据与同步记录由 `ArtworkStorage`（SQLite）统一持久化。
    元数据结构见 `Pixar2Tele.models.ArtworkMeta`。
    '''
    def __init__(
            self,
            bot: TeleBot,
            custom_api_server_url: str,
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
            database_file_path: str = None,
            telegram_proxy: str | dict = None,
        ):
        self.bot = bot

        self.DUSTBIN_ID = dustbin_id
        self.CHANNEL_ID = channel_id
        self.GROUP_ID = group_id
        self.METADATA_FILE_PATH = metadata_file_path
        self.RECORDS_FILE_PATH = records_file_path
        self.ERR404_PHOTO_FILE_PATH = err404_cover_file_path
        self.SAVE_PATH = save_path
        self.TEMP_PATH = temp_path

        if not database_file_path:
            base_dir = os.path.dirname(metadata_file_path) if metadata_file_path else './metadata'
            database_file_path = os.path.join(base_dir or '.', 'pixar2tele.db')
        self.DATABASE_FILE_PATH = database_file_path

        self.ILLUST_TYPE_DICT = {0:'插画', 1:'漫画', 2:'动图', 3:'小说'}

        self.Storage = ArtworkStorage(
            db_path=self.DATABASE_FILE_PATH,
            legacy_metadata_file_path=metadata_file_path,
            legacy_records_file_path=records_file_path,
        )
        # 保护“分配 syncNo -> 上传新作品 -> 写入数据库”临界区，避免并发同步与手动输入撞号
        self.upload_lock = threading.Lock()

        self.Pixiv = PixivTools(
            pixiv_user_id=pixiv_user_id, 
            save_path=save_path,
            headers=headers or dict(), 
            proxies=proxies,
        )
        self.Teleg = TelegramTools(
            bot=bot, 
            dustbin_id=dustbin_id, 
            temp_path=self.TEMP_PATH, 
            custom_api_server_url=custom_api_server_url,
            proxy=telegram_proxy,
        )

        # 日志
        self.logger = logging.getLogger('Pixar2Tele')


    def syncSingleArtwork(
            self,
            artwork: dict,
            gap_time: float = 2.8,
            max_tries: int = 5,
            timeout: float = 30,
        ):
        '''
        同步单个作品：未记录则下载上传并入库；已记录则按需更新元数据或重新上传。
        '''
        existing = self.Storage.getArtwork(artwork['id'])

        # 如果作品没有被同步过，需要下载和上传，会记录当前作品存活状态
        if existing is None:
            # 下载新作品，如果作品404，version=0，否则version=1
            (   artwork['pages'], artwork['existence'], artwork['version'], 
            ) = self.downloadNewArtwork(artwork, timeout)
            with self.upload_lock:
                # 再次确认未被并发的手动输入写入
                if not self.Storage.isRecorded(artwork['id']):
                    syncno = self.Storage.getNextSyncNo()
                    # 上传，无论作品是否404，都发送消息，404的消息封面即为pixiv的404页面图片
                    (   artwork['channelMessageId'], artwork['groupMessageId'], 
                        artwork['groupDocumentMessageIds'],
                    ) = self.uploadNewArtwork(syncno=syncno, artwork_info=artwork, 
                        gap_time=gap_time, max_tries=max_tries,
                    )
                    # 实时写入数据库
                    self.Storage.insertArtwork(artwork, sync_no=syncno)
        
        # 如果作品被同步过，检查更新，不会更新存活状态
        else:
            syncno, old_artwork = existing
            update_status = self.checkUpdateStatus(artwork, old_artwork)

            match update_status:
                case 'UpdateMeta' | 'Reupload':
                    # 更新元数据
                    updated_artwork = copy.deepcopy(old_artwork)
                    for key, val in artwork.items(): updated_artwork[key] = val
                    # 更新作品文件（如果需要）
                    if update_status == 'Reupload':
                        (   updated_artwork['pages'], updated_artwork['version'],
                        ) = self.downloadUpdatedArtwork(updated_artwork, timeout)
                    # 修改封面描述，并上传新文件（如果需要）
                    time.sleep(gap_time)
                    updated_artwork['groupDocumentMessageIds'] = self.updateArtworkMSG(
                        syncno=syncno, artwork_info=updated_artwork, 
                        need_reupload=(update_status=='Reupload'), 
                        doc_uploading_gap_time=gap_time,
                    )
                    # 仅在 Telegram 更新成功后写回数据库，不更新存活状态
                    self.Storage.updateArtwork(updated_artwork, update_existence=False)
                case 'NoUpdates': pass
                case _: raise NotImplementedError(f'没有实现 {update_status} 的功能。')


    def autoSync(
            self,
            feedback_chat_ids: list[int|str], 
            stop_event: Event,
            start_offset: int, 
            end_offset: int, 
            pace: int,
            gap_time: float = 2.8, 
            max_tries: int = 5, 
            timeout: float = 30,
        ):
        #TODO: 增加收藏被主动移除的标记

        num_sync = end_offset - start_offset

        # bot反馈
        feedback_messages: list[Message] = []
        curr_feedback_text = feedback_text = f'正在全量同步收藏夹……\n本次同步作品数量：{num_sync}'
        for chat_id in feedback_chat_ids:
            feedback_messages.append(autoRetry(self.bot.send_message)(chat_id, feedback_text))
        
        progress = 0
        existence_dict = dict()
        
        for offset in range(end_offset-pace, start_offset-pace, -pace):
            artwork_infos = self.Pixiv.getCollectionInfos(
                tag='', offset=max(0,offset), limit=min(pace,pace+offset), 
                rest='show', timeout=timeout)
            artwork_infos.reverse()
            # 获取起始作品的序号，用在起始反馈信息中
            if not progress and artwork_infos:
                first_syncno = self.Storage.getSyncNo(artwork_infos[0]['id'])
                if first_syncno is None: first_artwork_syncno = self.Storage.getNextSyncNo()
                else: first_artwork_syncno = first_syncno
                feedback_text += f'\n起始序号：{first_artwork_syncno}'
            
            try:
                for artwork in artwork_infos:
                    # 中止信号处理（每件作品均已实时落库，无需额外保存）
                    if stop_event.is_set():
                        return curr_feedback_text, feedback_messages

                    self.syncSingleArtwork(
                        artwork=artwork, gap_time=gap_time,
                        max_tries=max_tries, timeout=timeout,
                    )
                    
                    # 记录当前作品存活状态
                    existence_dict[str(artwork['id'])] = (int(artwork['authorUserId']) > 0)
                    progress += 1
            
                time.sleep(gap_time)
            
            except PixivAuthError: raise
            except Exception as e:
                raise RuntimeError(f"同步出错，当前作品：{artwork['id']}\n原始报错：{e}")
            
            # bot反馈
            if artwork_infos:
                try:
                    last_syncno = self.Storage.getSyncNo(artwork_infos[-1]['id'])
                    curr_feedback_text = feedback_text +\
                        f"\n当前序号：{last_syncno}" +\
                        f"\n进度：{100 * progress / num_sync :.2f}%"
                    for msg in feedback_messages:
                        autoRetry(self.bot.edit_message_text)(
                            curr_feedback_text, msg.chat.id, msg.id, parse_mode='HTML')
                except Exception as e:
                    raise RuntimeError(f"反馈消息更新出错，当前消息内容：{curr_feedback_text}\n原始报错：{e}")
        
        # 更新作品存活状态（全量模式：含全库 404 巡检）
        curr_feedback_text = self.updateExistences(
            feedback_text=curr_feedback_text, feedback_messages=feedback_messages, 
            checked_existence_dict=existence_dict, gap_time=gap_time, check_missing=True,
        )
        # 返回反馈消息
        return curr_feedback_text, feedback_messages


    def incrementalSync(
            self,
            feedback_chat_ids: list[int|str],
            stop_event: Event,
            total_count: int,
            pace: int = 48,
            stop_threshold: int = 20,
            gap_time: float = 2.8,
            max_tries: int = 5,
            timeout: float = 30,
        ):
        '''
        增量快扫同步：
        1. 若本地库为空，自动回退为全量同步；
        2. 否则从最新收藏往旧翻页探测，连续遇到 `stop_threshold` 条已同步且无更新的作品时停止；
        3. 将待处理列表反转为从旧到新顺序再下载上传，严格保持收藏顺序与 `#SYNC_` 序号递增。
        '''
        if self.Storage.countArtworks() == 0:
            full_pace = max(min(total_count // 50 if total_count >= 50 else total_count, 50), 1)
            return self.autoSync(
                feedback_chat_ids=feedback_chat_ids, stop_event=stop_event,
                start_offset=0, end_offset=total_count, pace=full_pace,
                gap_time=gap_time, max_tries=max_tries, timeout=timeout,
            )

        # bot反馈：阶段一（探测边界）
        feedback_messages: list[Message] = []
        curr_feedback_text = '正在增量扫描收藏夹……'
        for chat_id in feedback_chat_ids:
            feedback_messages.append(autoRetry(self.bot.send_message)(chat_id, curr_feedback_text))

        pending_artworks: list[dict] = []
        seen_ids: set[str] = set()
        existence_dict: dict[str, bool] = dict()
        unchanged_streak = 0
        scanned_count = 0
        offset = 0

        while offset < total_count:
            if stop_event.is_set():
                return curr_feedback_text, feedback_messages

            limit = min(pace, total_count - offset)
            artwork_infos = self.Pixiv.getCollectionInfos(
                tag='', offset=offset, limit=limit,
                rest='show', timeout=timeout,
            )
            if not artwork_infos: break

            for artwork in artwork_infos:
                if stop_event.is_set():
                    return curr_feedback_text, feedback_messages

                artwork_id = str(artwork['id'])
                if artwork_id in seen_ids: continue
                seen_ids.add(artwork_id)
                scanned_count += 1
                existence_dict[artwork_id] = (int(artwork['authorUserId']) > 0)

                existing = self.Storage.getArtwork(artwork_id)
                if existing is None:
                    pending_artworks.append(artwork)
                    unchanged_streak = 0
                else:
                    _, old_artwork = existing
                    if self.checkUpdateStatus(artwork, old_artwork) != 'NoUpdates':
                        pending_artworks.append(artwork)
                        unchanged_streak = 0
                    else:
                        unchanged_streak += 1
                        if unchanged_streak >= stop_threshold: break

            if unchanged_streak >= stop_threshold: break
            offset += len(artwork_infos)
            if offset < total_count: time.sleep(min(gap_time, 1.0))

        # 无新增也无更新，仅顺带检查扫描范围内是否有存活状态变动
        if not pending_artworks:
            curr_feedback_text = f'增量扫描完成（已扫描 {scanned_count} 个作品），未发现新增或更新的作品。'
            for msg in feedback_messages:
                autoRetry(self.bot.edit_message_text)(
                    curr_feedback_text, msg.chat.id, msg.id, parse_mode='HTML')
            curr_feedback_text = self.updateExistences(
                feedback_text=curr_feedback_text, feedback_messages=feedback_messages,
                checked_existence_dict=existence_dict, gap_time=gap_time, check_missing=False,
            )
            return curr_feedback_text, feedback_messages

        # 阶段二：反转为从旧到新的收藏顺序，按序同步
        pending_artworks.reverse()
        num_sync = len(pending_artworks)
        first_syncno = self.Storage.getSyncNo(pending_artworks[0]['id'])
        if first_syncno is None: first_artwork_syncno = self.Storage.getNextSyncNo()
        else: first_artwork_syncno = first_syncno

        feedback_text = (
            f'正在增量同步收藏夹……\n'
            f'已扫描：{scanned_count} 个 | 待同步：{num_sync} 个\n'
            f'起始序号：{first_artwork_syncno}'
        )
        curr_feedback_text = feedback_text
        for msg in feedback_messages:
            autoRetry(self.bot.edit_message_text)(
                curr_feedback_text, msg.chat.id, msg.id, parse_mode='HTML')

        report_step = max(1, num_sync // 20)
        for idx, artwork in enumerate(pending_artworks, start=1):
            if stop_event.is_set():
                return curr_feedback_text, feedback_messages
            try:
                self.syncSingleArtwork(
                    artwork=artwork, gap_time=gap_time,
                    max_tries=max_tries, timeout=timeout,
                )
            except PixivAuthError: raise
            except Exception as e:
                raise RuntimeError(f"增量同步出错，当前作品：{artwork['id']}\n原始报错：{e}")

            if idx % report_step == 0 or idx == num_sync:
                last_syncno = self.Storage.getSyncNo(artwork['id'])
                curr_feedback_text = feedback_text +\
                    f"\n当前序号：{last_syncno}" +\
                    f"\n进度：{100 * idx / num_sync :.2f}%"
                try:
                    for msg in feedback_messages:
                        autoRetry(self.bot.edit_message_text)(
                            curr_feedback_text, msg.chat.id, msg.id, parse_mode='HTML')
                except Exception as e:
                    raise RuntimeError(f"反馈消息更新出错，当前消息内容：{curr_feedback_text}\n原始报错：{e}")
            time.sleep(gap_time)

        # 仅更新本次扫描范围内发现的存活状态变动，不发起额外 404 巡检请求
        curr_feedback_text = self.updateExistences(
            feedback_text=curr_feedback_text, feedback_messages=feedback_messages,
            checked_existence_dict=existence_dict, gap_time=gap_time, check_missing=False,
        )
        return curr_feedback_text, feedback_messages
    

    def manuallyInputArtwork(
            self,
            artwork_info: dict,
            gap_time: float = 2.8,
            max_tries: int = 5,
            **kwargs,
        ):
        '''
        手动输入作品。字段说明见 `Pixar2Tele.models.ArtworkMeta`。
        '''
        with self.upload_lock:
            if self.Storage.isRecorded(artwork_info['id']): return False
            # 获取作品同步序号
            syncno = self.Storage.getNextSyncNo()
            # 补充referer和pageCount
            artwork_info = copy.deepcopy(artwork_info)
            artwork_info['id'] = str(artwork_info['id'])
            artwork_info['referer'] = f"https://www.pixiv.net/artworks/{artwork_info['id']}"
            artwork_info['pageCount'] = len(artwork_info['pages'])
            # 上传，无论作品是否404，都发送消息，404的消息封面即为pixiv的404页面图片
            (   artwork_info['channelMessageId'], artwork_info['groupMessageId'], 
                artwork_info['groupDocumentMessageIds'],
            ) = self.uploadNewArtwork(syncno=syncno, artwork_info=artwork_info, 
                gap_time=gap_time, max_tries=max_tries,
            )
            # 写入数据库
            self.Storage.insertArtwork(artwork_info, sync_no=syncno)
        # 成功
        return True
    

    def manuallyModifyArtwork(
            self,
            new_artwork_info: dict,
            gap_time: float = 1,
            **kwargs,
        ):
        '''
        手动修改作品。字段说明见 `Pixar2Tele.models.ArtworkMeta`（`id` 必填）。
        '''
        existing = self.Storage.getArtwork(new_artwork_info['id'])
        if existing is None: return False
        # 获取旧的元数据信息
        syncno, old_artwork_info = existing
        # 用新的元数据进行更新
        updated_artwork_info = copy.deepcopy(old_artwork_info)
        for key, val in new_artwork_info.items():
            if key in updated_artwork_info: updated_artwork_info[key] = val
        updated_artwork_info['id'] = str(updated_artwork_info['id'])
        updated_artwork_info['pageCount'] = len(updated_artwork_info['pages'])
        # 更新作品频道消息，如有新文件则上传
        updated_artwork_info['groupDocumentMessageIds'] = self.updateArtworkMSG(
            syncno=syncno, artwork_info=updated_artwork_info, 
            need_reupload=('pages' in new_artwork_info), 
            doc_uploading_gap_time=gap_time,
        )
        # 写入数据库
        self.Storage.updateArtwork(updated_artwork_info, update_existence=True)
        # 成功
        return True
        
    

    def updateExistences(
            self,
            feedback_text: str,
            feedback_messages: list[Message],
            checked_existence_dict: dict[str, bool],
            gap_time: float,
            check_missing: bool = True,
        ) -> str:
        '''
        更新作品存活状态。`check_missing=False` 时仅检查 `checked_existence_dict` 覆盖范围内的作品，不发起额外 404 查询。
        '''
        # 检查有哪些作品存活状态发生变化
        records = self.Storage.getAllRecords()
        ids_to_update = []
        for row in records:
            illust_id = row['id']
            if illust_id not in checked_existence_dict:
                if check_missing and self.Pixiv.exists(illust_id) != row['existence']:
                    ids_to_update.append((illust_id, not row['existence']))
                    time.sleep(gap_time)
            elif checked_existence_dict[illust_id] != row['existence']:
                ids_to_update.append((illust_id, not row['existence']))
        
        # 增量模式下若无变动则不追加冗余提示行
        if not check_missing and not ids_to_update: return feedback_text

        # 反馈消息
        feedback_text += f'\n{len(ids_to_update)} 个作品存活状态改变'
        for msg in feedback_messages:
            autoRetry(self.bot.edit_message_text)(
                feedback_text, msg.chat.id, msg.id, parse_mode='HTML')
        
        # 更新频道消息并写回数据库
        for illust_id, new_existence in ids_to_update:
            existing = self.Storage.getArtwork(illust_id)
            if existing is None: continue
            syncno, artwork_meta = existing
            updated_meta = copy.deepcopy(artwork_meta)
            updated_meta['existence'] = new_existence
            self.updateArtworkMSG(
                syncno, updated_meta, 
                need_reupload=False, doc_uploading_gap_time=0,
            )
            self.Storage.updateExistence(illust_id, new_existence)
            # 反馈消息
            feedback_text += f"\n<code>{illust_id}</code> " +\
                f"{'活了' if new_existence else '死了'}"
            for msg in feedback_messages:
                autoRetry(self.bot.edit_message_text)(
                    feedback_text, msg.chat.id, msg.id, parse_mode='HTML')
            time.sleep(gap_time)
        
        return feedback_text


    def checkUpdateStatus(
            self,
            new_artwork_info: dict,
            old_artwork: dict,
        ) -> str:
        # 作品存活，检查需要更新什么
        if int(new_artwork_info['authorUserId']) > 0:
            # 如果修改时间变动，则需要重新下载和上传图片文件，同时更新元数据
            if old_artwork['updateDate'] != new_artwork_info['updateDate']:
                return 'Reupload'
            # 否则检查其他值是否更新，只需更新元数据
            else:
                for key, val in new_artwork_info.items():
                    if val != old_artwork.get(key): return 'UpdateMeta'
                else: return 'NoUpdates'

        # 作品404
        else: return 'NoUpdates'
    

    def downloadUpdatedArtwork(
            self,
            artwork_info: dict,
            timeout: float,
        ):
        version = 1 + artwork_info['version']
        pages = self.Pixiv.downloadArtwork(
            illust_id=artwork_info['id'], version=version, 
            illust_type=artwork_info['illustType'],
            referer=artwork_info['referer'], timeout=timeout,
        )
        return pages, version
    

    def updateArtworkMSG(
            self,
            syncno: int,
            artwork_info: dict,
            need_reupload: bool,
            doc_uploading_gap_time: float = 2.8,
        ) -> list[int]:
        '''
        修改封面描述，根据情况决定是否重新上传。
        
        :return: 如果需要重新上传，则返回新文件的群组消息ID列表，否则返回旧列表。
        :rtype: `list[int]`
        '''
        # 更新封面
        try:
            if need_reupload:
                cover_path = os.path.join(self.SAVE_PATH, artwork_info['pages'][0])
            else: cover_path = None
            self.Teleg.updatePhoto(
                chat_id=self.CHANNEL_ID, message_id=artwork_info['channelMessageId'],
                caption=self.genCaption(syncno, **artwork_info), parse_mode='HTML',
                photo_path=cover_path,
            )
        except Exception as e:
            raise MessageSendingFailed(
                f"频道消息更新出错，"
                f"chat_id ({self.CHANNEL_ID})，"
                f"消息id ({artwork_info['channelMessageId']})。"
                f"\n原始报错：{e}"
            )

        # 重新上传图片文件
        if need_reupload:
            group_document_msg_ids = []
            for page in artwork_info['pages']:
                try:
                    group_document_msg_ids += self.Teleg.sendFile(
                        file_path=os.path.join(self.SAVE_PATH, page),
                        chat_id=self.GROUP_ID, reply_to_msg_id=artwork_info['groupMessageId'],
                        gap_time_for_sending_zip_volumes=doc_uploading_gap_time,
                    )
                except Exception as e:
                    raise MessageSendingFailed(
                        f"文件上传出错，"
                        f"chat_id ({self.GROUP_ID})，"
                        f"消息id ({artwork_info['channelMessageId']})。"
                        f"\n原始报错：{e}"
                    )
                time.sleep(doc_uploading_gap_time)
            return group_document_msg_ids
        else: return artwork_info['groupDocumentMessageIds']


    def downloadNewArtwork(
            self,
            artwork_info: dict,
            timeout: float,
        ):
        # 如果作品404
        if int(artwork_info['authorUserId']) <= 0:
            pages = []
            existence = False
            version = 0
        # 如果作品存活
        else:
            pages = self.Pixiv.downloadArtwork(
                illust_id=artwork_info['id'], version=1, 
                illust_type=artwork_info['illustType'],
                referer=artwork_info['referer'], timeout=timeout,
            )
            existence = True
            version = 1
        # 返回值
        return pages, existence, version


    def uploadNewArtwork(
            self,
            syncno: int,
            artwork_info: dict,
            gap_time: float = 2.8,
            max_tries: int = 5,
        ) -> tuple[int, int, list[int]]:
        '''
        将下载好的作品上传到收藏频道和群组。

        :return: 封面的频道消息ID
        :rtype: `int`
        :return: 封面的群组消息ID
        :rtype: `int`
        :return: 文件的群组消息ID列表
        :rtype: `list[int]`
        '''
        # 发送封面，如果404，发送self.ERR404_PHOTO_FILE_PATH做为封面图
        pages = artwork_info['pages']
        if pages: cover_path = os.path.join(self.SAVE_PATH, pages[0])
        else: cover_path = self.ERR404_PHOTO_FILE_PATH
        (   channel_cover_msg_id, group_cover_msg_id,
        ) = self.Teleg.sendPhoto2Channel(
            photo_path=cover_path, caption=self.genCaption(syncno, **artwork_info),
            channel_id=self.CHANNEL_ID, chat_group_id=self.GROUP_ID, parse_mode='HTML',
            retry_gap_time=gap_time, max_tries=max_tries,
        )
        # 在群组中取消所有置顶
        try: autoRetry(self.bot.unpin_all_chat_messages)(self.GROUP_ID)
        except Exception as e:
            self.logger.warning(f"群组取消置顶失败（chat_id={self.GROUP_ID}），已忽略：{e}")
        # 发送作品文件
        try:
            group_document_msg_ids = []
            for page in pages:
                group_document_msg_ids += self.Teleg.sendFile(
                    file_path=os.path.join(self.SAVE_PATH, page),
                    chat_id=self.GROUP_ID, reply_to_msg_id=group_cover_msg_id,
                    gap_time_for_sending_zip_volumes=gap_time,
                )
                time.sleep(gap_time)
        except Exception as e:
            # 删除封面
            autoRetry(self.bot.delete_message)(self.CHANNEL_ID, channel_cover_msg_id)
            raise e
        
        return channel_cover_msg_id, group_cover_msg_id, group_document_msg_ids


    def genCaption(
            self,
            syncno: int, id: int, title: str, illustType: int,
            authorScreenName: str, authorUserId: int,
            bookmarkTags: list[str], tags: list[str],
            pageCount: int, referer: str, existence: bool,
            createDate: str, updateDate: str,
            *args, **kwargs,
        ):
        createDate = datetime.fromisoformat(createDate)
        updateDate = datetime.fromisoformat(updateDate)
        bookmark_tags_plain = '#' + ' #'.join(bookmarkTags) if bookmarkTags else ''

        # 按渲染后的纯文本长度控制 Telegram 图片描述 1024 字符上限
        base_plain = \
            f"序号：#SYNC_{syncno}\n" +\
            f"收藏标签：{bookmark_tags_plain}\n\n" +\
            f"标题：{str(title)}\n" +\
            f"作品ID：{id}{' (#ERR404)' if not existence else ''}\n" +\
            f"作者：{str(authorScreenName)}\n" +\
            f"作者ID：{authorUserId}\n\n" +\
            f"页数：{pageCount}    链接：PIXIV    " +\
            f"类型：{self.ILLUST_TYPE_DICT[illustType]}\n" +\
            f"发布于：{createDate :%y/%m/%d %H:%M:%S %z}\n" +\
            f"修改于：{updateDate :%y/%m/%d %H:%M:%S %z}\n\n" +\
            f"标签："
        max_tags_len = max(0, 1024 - len(base_plain))

        tags_plain = '#' + ' #'.join(tags) if tags else ''
        if len(tags_plain) > max_tags_len:
            kept_tags = list(tags)
            while kept_tags:
                kept_tags.pop()
                candidate = ('#' + ' #'.join(kept_tags) + ' ...') if kept_tags else '...'
                if len(candidate) <= max_tags_len:
                    tags_plain = candidate
                    break
            else: tags_plain = '...'[:max_tags_len]

        caption = \
            f"序号：#SYNC_{syncno}\n" +\
            f"收藏标签：{escape(bookmark_tags_plain)}\n\n" +\
            f"标题：{escape(str(title))}\n" +\
            f"作品ID：<code>{id}</code>{' (#ERR404)' if not existence else ''}\n" +\
            f"作者：{escape(str(authorScreenName))}\n" +\
            f"作者ID：<code>{authorUserId}</code>\n\n" +\
            f"页数：{pageCount}    链接：<a href=\"{referer}\">PIXIV</a>    " +\
            f"类型：{self.ILLUST_TYPE_DICT[illustType]}\n" +\
            f"发布于：{createDate :%y/%m/%d %H:%M:%S %z}\n" +\
            f"修改于：{updateDate :%y/%m/%d %H:%M:%S %z}\n\n" +\
            f"标签：{escape(tags_plain)}"
        return caption


    def isArtworkRecorded(self, artwork_id):
        return self.Storage.isRecorded(artwork_id)


