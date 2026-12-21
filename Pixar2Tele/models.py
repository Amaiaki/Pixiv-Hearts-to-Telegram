from datetime import datetime
from dataclasses import dataclass, field, asdict, fields



REQUIRED_INPUT_KEYS = (
    'id',
    'illustType',
    'title',
    'tags',
    'createDate',
    'updateDate',
    'authorScreenName',
    'authorUserId',
    'bookmarkTags',
    'version',
    'existence',
)



def _isStrictInt(val) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _isStrList(val) -> bool:
    return isinstance(val, list) and all(isinstance(item, str) for item in val)


def _isValidIsoDate(val) -> bool:
    if not isinstance(val, str): return False
    try:
        dt = datetime.fromisoformat(val)
        return dt.tzinfo is not None
    except ValueError: return False


FIELD_VALIDATORS = {
    'id': lambda v: isinstance(v, str) and len(v) > 0,
    'illustType': lambda v: _isStrictInt(v) and 0 <= v <= 2,
    'title': lambda v: isinstance(v, str),
    'tags': _isStrList,
    'createDate': _isValidIsoDate,
    'updateDate': _isValidIsoDate,
    'authorScreenName': lambda v: isinstance(v, str),
    'authorUserId': lambda v: isinstance(v, str),
    'bookmarkTags': _isStrList,
    'version': lambda v: _isStrictInt(v) and v >= 0,
    'existence': lambda v: isinstance(v, bool),
}



@dataclass
class ArtworkMeta:
    '''
    作品元数据模型，字段名与存储 JSON 保持一致。
    '''
    id: str
    illustType: int = 0
    pageCount: int = 0
    title: str = ''
    tags: list[str] = field(default_factory=list)
    createDate: str = ''
    updateDate: str = ''
    authorScreenName: str = ''
    authorUserId: str = '0'
    bookmarkTags: list[str] = field(default_factory=list)
    referer: str = ''
    pages: list[str] = field(default_factory=list)
    existence: bool = True
    version: int = 0
    channelMessageId: int | None = None
    groupMessageId: int | None = None
    groupDocumentMessageIds: list[int] = field(default_factory=list)


    def toDict(self) -> dict:
        return asdict(self)


    @classmethod
    def fromDict(cls, data: dict) -> 'ArtworkMeta':
        valid_fields = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        if 'id' in filtered: filtered['id'] = str(filtered['id'])
        if 'authorUserId' in filtered: filtered['authorUserId'] = str(filtered['authorUserId'])
        return cls(**filtered)



def validateArtworkDict(raw: dict, require_all: bool = True) -> tuple[dict, str | None]:
    '''
    统一校验作品元数据字段，供手动输入与手动修改共用。

    :param raw: 待校验的原始字典。
    :param require_all: True 时校验所有必填项（/input）；False 时仅强制校验 `id` 及传入字段（/modify）。
    :return: `(validated_dict, error_key)`，全部合法时 `error_key` 为 `None`。
    :rtype: `tuple[dict, str | None]`
    '''
    validated = dict()

    if require_all:
        for key in REQUIRED_INPUT_KEYS:
            if key not in raw or not FIELD_VALIDATORS[key](raw[key]):
                return dict(), key
            validated[key] = raw[key]
        return validated, None

    if 'id' not in raw or not FIELD_VALIDATORS['id'](raw['id']):
        return dict(), 'id'

    for key, val in raw.items():
        if key in FIELD_VALIDATORS:
            if not FIELD_VALIDATORS[key](val):
                return dict(), key
            validated[key] = val

    return validated, None
