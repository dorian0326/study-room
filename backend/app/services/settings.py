"""业务参数读写与规则版本快照（GAP-A08）。

库中只保存被修改过的键，其余取 BusinessSettings 默认值；每次参数变更
生成一个新的 PolicyVersion，预约记录创建时所依据的版本，历史裁决可重现。
"""

import json

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import PolicyVersion, SystemSetting, User
from app.schemas.admin import BusinessSettings
from app.timeutil import now


def get_business_settings(session: Session) -> BusinessSettings:
    stored = {s.key: json.loads(s.value) for s in session.scalars(select(SystemSetting))}
    known = {k: v for k, v in stored.items() if k in BusinessSettings.model_fields}
    return BusinessSettings.model_validate(known)


def current_policy_version(session: Session) -> PolicyVersion:
    """返回当前规则版本；库中尚无版本时以当前参数生成初始版本。调用方负责事务。"""
    latest = session.scalar(select(PolicyVersion).order_by(PolicyVersion.version.desc()).limit(1))
    if latest is not None:
        return latest
    initial = PolicyVersion(
        version=1,
        settings_json=json.dumps(get_business_settings(session).model_dump(mode="json")),
        created_at=now(),
    )
    session.add(initial)
    session.flush()
    return initial


def settings_for_policy_version(
    session: Session, policy_version_id: int | None
) -> BusinessSettings:
    """按规则版本快照还原业务参数；无快照时回退到当前参数。"""
    if policy_version_id is not None:
        row = session.get(PolicyVersion, policy_version_id)
        if row is not None:
            stored = json.loads(row.settings_json)
            known = {k: v for k, v in stored.items() if k in BusinessSettings.model_fields}
            return BusinessSettings.model_validate(known)
    return get_business_settings(session)


def save_business_settings(session: Session, new: BusinessSettings, operator: User) -> dict:
    """写入变化的键并生成新规则版本，返回 {key: (旧值, 新值)}。调用方负责事务。"""
    old = get_business_settings(session).model_dump(mode="json")
    changed = {}
    for key, value in new.model_dump(mode="json").items():
        if old[key] == value:
            continue
        changed[key] = (old[key], value)
        row = session.get(SystemSetting, key) or SystemSetting(key=key)
        row.value = json.dumps(value)
        row.updated_at = now()
        row.updated_by = operator.id
        session.add(row)
    if changed:
        next_version = int(session.scalar(select(func.max(PolicyVersion.version))) or 0) + 1
        session.add(
            PolicyVersion(
                version=next_version,
                settings_json=json.dumps(new.model_dump(mode="json")),
                created_at=now(),
                created_by=operator.id,
            )
        )
        session.flush()
    return changed
