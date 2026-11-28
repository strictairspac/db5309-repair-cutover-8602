"""针渡修衣工时换版的输入契约及切换验收单。

本版在整单改时之外接收门店断网期间的设备补记：补记按修衣单和设备各自从 1 号
起编，联网后可乱序、分批重传。整单改时仍按版次取值，并带上各设备已经算入工时
的报到号；验收只把报到号以外的补记加到同一版底数上，重试同一条补记不重复加时。
已计范围外出现缺号时，后续补记照收，验收报「待核」；缺号补齐或被更高版次整单
改时覆盖后，再按 15 分钟刻度验收。
"""

from collections import Counter
from decimal import Decimal
import re

from .repair_migration import RepairMigration

TICKET_PATTERN = r"[A-Z][A-Z0-9-]{0,31}"
HOURS_PATTERN = r"(?:0|[1-9][0-9]{0,2})(?:\.[0-9]{1,6})?"

SPEC = {
    "name": "针渡修衣·工时刻度换版",
    "summary": "在门店断网补记分钟、整单改时与乱序补传并发时回填整数刻度，核验补记缺号、重复与版次后签发切换结论。",
    "customer": "针渡修衣连锁结算组与门店调度组",
    "entity_labels": ["修衣工单", "分批回填", "切换验收"],
    "field_labels": {
        "batch_size": "每批工单数", "max_batches": "本次最多执行批次",
        "orders": "存量修衣工单", "events": "整单改时", "supplements": "设备补记",
        "ticket": "工单号", "legacy_hours": "旧工时（小时，十进制字符串）",
        "revision": "版次", "after_batch": "交错批次（0 为回填前）",
        "devices": "设备报到号", "device": "设备", "seq": "补记号",
        "minutes": "补记分钟",
    },
    "guidance": "每 15 分钟换 1 刻度。设备补记按修衣单和设备从 1 号起，可乱序补传；"
                "整单改时按版次取值，并声明各设备已算入工时的报到号。"
                "报到号及以前不再加时，报到号以外已收的补记照加；重复补传只记一次。"
                "已收补记出现缺号时验收报待核，缺号补齐或被更高版次整单改时覆盖后按原精度再验收。",
    "sample": {
        "batch_size": 2,
        "max_batches": 3,
        "orders": [
            {"ticket": "ZD-101", "legacy_hours": "1.25", "revision": 3, "devices": {"S1": 2}},
            {"ticket": "ZD-102", "legacy_hours": "0.75", "revision": 1, "devices": {}},
            {"ticket": "ZD-103", "legacy_hours": "2.00", "revision": 4, "devices": {}},
            {"ticket": "ZD-104", "legacy_hours": "0.10", "revision": 1, "devices": {}},
            {"ticket": "ZD-105", "legacy_hours": "0.00", "revision": 1, "devices": {}},
        ],
        "events": [
            # 整单改时按版次取最新值，并声明 S1 报到的 2 号及以前已算入 1.75 小时。
            {"ticket": "ZD-101", "legacy_hours": "1.75", "revision": 4, "after_batch": 1,
             "devices": {"S1": 2}},
            {"ticket": "ZD-101", "legacy_hours": "1.25", "revision": 3, "after_batch": 1,
             "devices": {"S1": 2}},
            {"ticket": "ZD-101", "legacy_hours": "1.75", "revision": 4, "after_batch": 1,
             "devices": {"S1": 2}},
            {"ticket": "ZD-104", "legacy_hours": "0.50", "revision": 2, "after_batch": 2,
             "devices": {}},
            {"ticket": "ZD-100", "legacy_hours": "0.25", "revision": 1, "after_batch": 2,
             "devices": {}},
            # 第三批的整单改时把报到号推到 4 号，覆盖此前 4 号先到留下的缺号。
            {"ticket": "ZD-101", "legacy_hours": "2.00", "revision": 5, "after_batch": 3,
             "devices": {"S1": 4}},
        ],
        "supplements": [
            # 报到号 2 及以前已算入 1.25 小时，1 号照收但不重复加时。
            {"ticket": "ZD-101", "device": "S1", "seq": 1, "minutes": 20, "after_batch": 1},
            # 4 号先到、3 号未到：验收报待核，这条照收；第三批报到号推到 4 号后消解。
            {"ticket": "ZD-101", "device": "S1", "seq": 4, "minutes": 10, "after_batch": 2},
            {"ticket": "ZD-102", "device": "S1", "seq": 1, "minutes": 10, "after_batch": 1},
            # 乱序补传：3 号先于 2 号到达。
            {"ticket": "ZD-102", "device": "S1", "seq": 3, "minutes": 5, "after_batch": 2},
            # 缺号补齐后按原精度验收。
            {"ticket": "ZD-102", "device": "S1", "seq": 2, "minutes": 15, "after_batch": 3},
            {"ticket": "ZD-103", "device": "S2", "seq": 1, "minutes": 15, "after_batch": 2},
            # 同一条补记重传，内容一致，不重复加时。
            {"ticket": "ZD-103", "device": "S2", "seq": 1, "minutes": 15, "after_batch": 3},
        ],
    },
    "expect": {
        "执行批次": 3, "一致工单": 6, "回填写入": 3, "竞态拦截": 1,
        "未消费事件": 0, "同版冲突事件": 0, "待核工单": 0,
        "补记同号冲突": 0, "待收补记": 0,
        "已收补记": 6, "重复补记": 1, "补记加时分钟": 45,
        "计费刻度": 25, "切换门禁": "允许切换",
    },
}

TOP_FIELDS = {"batch_size", "max_batches", "orders", "events"}
OPTIONAL_FIELDS = {"supplements"}


def _require_integer(value, label, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{label}须为 {lower} 至 {upper} 的整数")


def _require_ticket(value, label):
    if not isinstance(value, str) or re.fullmatch(TICKET_PATTERN, value) is None:
        raise ValueError(f"{label}须以大写字母开头，仅含大写字母、数字或连字符，最多 32 位")


def _require_hours(value, label):
    if (not isinstance(value, str) or re.fullmatch(HOURS_PATTERN, value) is None
            or Decimal(value) > 168):
        raise ValueError(f"{label}旧工时须为 0 至 168 的十进制字符串，最多 6 位小数")


def _require_devices(value, label):
    if not isinstance(value, dict) or len(value) > 1000:
        raise ValueError(f"{label}设备报到号须为最多 1000 项的映射")
    for device, number in value.items():
        _require_ticket(device, f"{label}设备")
        if type(number) is not int or number < 0:
            raise ValueError(f"{label}设备 {device} 的报到号须为非负整数")


def validate(payload):
    if (not isinstance(payload, dict) or not payload.keys() >= TOP_FIELDS
            or not payload.keys() <= TOP_FIELDS | OPTIONAL_FIELDS):
        raise ValueError("请提供每批工单数、批次上限、存量工单和整单改时，可选提供设备补记")
    _require_integer(payload["batch_size"], "每批工单数", 1, 1000)
    _require_integer(payload["max_batches"], "批次上限", 0, 5000)
    seen = set()
    for key, label in (("orders", "存量工单"), ("events", "整单改时")):
        rows = payload[key]
        if not isinstance(rows, list) or len(rows) > 5000:
            raise ValueError(f"{label}须为最多 5000 项的数组")
        required = {"ticket", "legacy_hours", "revision"}
        allowed = required | {"devices"}
        if key == "events":
            allowed.add("after_batch")
        for number, row in enumerate(rows, 1):
            location = f"{label}第 {number} 行"
            if not isinstance(row, dict) or not row.keys() >= required or not row.keys() <= allowed:
                raise ValueError(f"{location}字段缺失或未知")
            _require_ticket(row["ticket"], f"{location}工单号")
            _require_hours(row["legacy_hours"], location)
            _require_integer(row["revision"], f"{location}版次", 1, 2147483647)
            if "devices" in row:
                _require_devices(row["devices"], location)
            if key == "events":
                _require_integer(row["after_batch"], f"{location}交错批次", 0, 5000)
            else:
                if row["ticket"] in seen:
                    raise ValueError(f"重复存量工单 {row['ticket']}")
                seen.add(row["ticket"])
    supplements = payload.get("supplements", [])
    if not isinstance(supplements, list) or len(supplements) > 5000:
        raise ValueError("设备补记须为最多 5000 项的数组")
    for number, row in enumerate(supplements, 1):
        location = f"设备补记第 {number} 行"
        if not isinstance(row, dict) or row.keys() != {"ticket", "device", "seq", "minutes", "after_batch"}:
            raise ValueError(f"{location}字段缺失或未知")
        _require_ticket(row["ticket"], f"{location}工单号")
        _require_ticket(row["device"], f"{location}设备")
        _require_integer(row["seq"], f"{location}补记号", 1, 2147483647)
        _require_integer(row["minutes"], f"{location}补记分钟", 0, 168 * 60)
        _require_integer(row["after_batch"], f"{location}交错批次", 0, 5000)


def _checks(data):
    counts = Counter(row["verdict"] for row in data["orders"])
    event_counts = Counter(row["status"] for row in data["events"])
    checks = [
        ("存在可验收工单", len(data["orders"]), bool(data["orders"])),
        ("待核工单", counts["待核"], counts["待核"] == 0),
        ("不可转换工单", counts["不可转换"], counts["不可转换"] == 0),
        ("待回填工单", counts["待回填"], counts["待回填"] == 0),
        ("影子版次不一致", counts["版次不一致"], counts["版次不一致"] == 0),
        ("影子刻度不一致", counts["刻度不一致"], counts["刻度不一致"] == 0),
        ("补记同号冲突", counts["补记同号冲突"], counts["补记同号冲突"] == 0),
        ("待收补记", data["pending"], data["pending"] == 0),
        ("待重放事件", event_counts["待消费"], event_counts["待消费"] == 0),
        ("同版冲突事件", event_counts["同版冲突"], event_counts["同版冲突"] == 0),
    ]
    return checks, counts, event_counts


def _verdict(checks):
    blockers = [label for label, _, passed in checks if not passed]
    return ("暂缓切换", blockers) if blockers else ("允许切换", [])


def _status(data):
    checks, counts, event_counts = _checks(data)
    verdict, blockers = _verdict(checks)
    return {
        "门禁": verdict,
        "待核工单": counts["待核"],
        "补记同号冲突": counts["补记同号冲突"],
        "待收补记": data["pending"],
        "待回填工单": counts["待回填"],
        "不可转换工单": counts["不可转换"],
        "未消费事件": event_counts["待消费"] + event_counts["同版冲突"],
        "阻断项": blockers,
    }


def _device_text(devices):
    return "、".join(f"{device}={number}" for device, number in sorted(devices.items())) or "无"


def _missing_text(missing):
    return "、".join(
        f"{item['设备']}缺{','.join(str(seq) for seq in item['缺号'])}" for item in missing
    ) or "无"


def _report(data, batches, races, trail):
    checks, counts, event_counts = _checks(data)
    verdict, blockers = _verdict(checks)
    if blockers:
        summary = f"暂缓切换，需处理{'、'.join(blockers)}。"
    else:
        summary = (
            f"允许切换，{counts['一致']} 张工单的同一版底数与对应补记按 15 分钟刻度对齐，"
            "补记缺号、重复与同号冲突均已处理，变更队列已清空。"
        )
    billable = sum(row["effective_ticks"] for row in data["orders"]
                   if row["verdict"] == "一致" and row["effective_ticks"] is not None)
    missing_rows = [
        {"工单号": row["ticket"], "设备": item["设备"], "已计到号": item["已计到号"],
         "已收最大号": item["已收最大号"], "缺号": item["缺号"]}
        for row in data["orders"] for item in row["missing"]
    ]
    return {
        "summary": summary,
        "metrics": {
            "切换门禁": verdict, "执行批次": len(batches), "一致工单": counts["一致"],
            "回填写入": sum(batch["回填写入"] for batch in batches), "竞态拦截": len(races),
            "待回填工单": counts["待回填"], "不可转换工单": counts["不可转换"],
            "影子不一致": counts["版次不一致"] + counts["刻度不一致"],
            "未消费事件": event_counts["待消费"] + event_counts["同版冲突"],
            "同版冲突事件": event_counts["同版冲突"],
            "待核工单": counts["待核"], "补记同号冲突": counts["补记同号冲突"],
            "待收补记": data["pending"], "已收补记": data["received"],
            "重复补记": data["duplicates"],
            "补记加时分钟": sum(row["included_minutes"] for row in data["orders"]),
            "计费刻度": billable,
        },
        "sections": [
            {"title": "切换门禁", "rows": [
                {"核对项": label, "工单或事件数": count, "判定": "通过" if passed else "阻断"}
                for label, count, passed in checks
            ]},
            {"title": "工单读数", "rows": [
                {"工单号": row["ticket"], "旧工时（小时）": row["legacy_hours"],
                 "当前版次": row["revision"], "设备报到号": _device_text(row["devices"]),
                 "影子刻度": row["shadow_ticks"], "影子版次": row["shadow_revision"],
                 "号外补记（分钟）": row["included_minutes"],
                 "已计范围补记": row["excluded_by_base"],
                 "缺号": _missing_text(row["missing"]),
                 "验收工时（分钟）": row["effective_minutes"],
                 "验收刻度": row["effective_ticks"], "判定": row["verdict"]}
                for row in data["orders"]
            ]},
            {"title": "补记验收轨迹", "rows": trail},
            {"title": "补记缺号", "rows": missing_rows or [{"提示": "已收补记范围内无缺号"}]},
            {"title": "设备补记", "rows": [
                {"补记序号": row["seq"], "到达批次": row["after_batch"], "工单号": row["ticket"],
                 "设备": row["device"], "补记号": row["sup_seq"], "补记分钟": row["minutes"],
                 "判定": row["status"], "说明": row["note"]}
                for row in data["supplements"]
            ]},
            {"title": "分批回填", "rows": batches},
            {"title": "过期快照写入凭据", "rows": races},
            {"title": "整单改时消费", "rows": [
                {"事件序号": row["seq"], "交错批次": row["after_batch"], "工单号": row["ticket"],
                 "提交工时（小时）": row["legacy_hours"], "提交版次": row["revision"],
                 "设备报到号": _device_text(row["devices"]),
                 "消费时工单版次": row["observed_revision"], "判定": row["status"]}
                for row in data["events"]
            ]},
        ],
    }


def _rehearse(payload, engine):
    validate(payload)
    if engine.dialect.name != "postgresql":
        raise ValueError("工时迁移演练需要 PostgreSQL")
    migration = RepairMigration(engine)
    migration.install(payload["orders"], payload["events"], payload.get("supplements", []))
    try:
        replay_phases = {row["after_batch"] for row in payload["events"]}
        supplement_phases = {row["after_batch"] for row in payload.get("supplements", [])}
        if 0 in replay_phases:
            migration.replay(0)
        if 0 in supplement_phases:
            migration.apply_supplements(0)
        cursor, batches, races, trail = "", [], [], []
        for number in range(1, payload["max_batches"] + 1):
            batch = migration.backfill(cursor, payload["batch_size"], number,
                                       number in replay_phases)
            if batch is None:
                break
            evidence, skipped = batch
            batches.append(evidence)
            races.extend(skipped)
            cursor = evidence["最后工单"]
            # Acceptance after each batch shows the transient 待核 state and its clearance.
            status = _status(migration.acceptance())
            trail.append({"批次": number,
                          **{key: status[key] for key in
                             ("待核工单", "补记同号冲突", "待收补记", "待回填工单",
                              "不可转换工单", "未消费事件")},
                          "门禁": status["门禁"]})
        data = migration.acceptance()
        return data, batches, races, trail
    finally:
        migration.close()


def solve(payload, engine):
    data, batches, races, trail = _rehearse(payload, engine)
    return _report(data, batches, races, trail)


def acceptance(payload, engine):
    """验收接口：只签发门禁结论，不改写工单。

    与演练一样按交错批次消费整单改时与设备补记，并在一块可重复读快照上同时读取
    工单与补记。缺号未补齐时报「待核」并阻断切换。
    """
    data, batches, races, trail = _rehearse(payload, engine)
    report = _report(data, batches, races, trail)
    status = _status(data)
    return {
        "门禁": status["门禁"],
        "结论": report["summary"],
        "阻断项": status["阻断项"],
        "待核工单": [
            {"工单号": row["ticket"],
             "已计到号": _device_text({item["设备"]: item["已计到号"] for item in row["missing"]}),
             "缺号": _missing_text(row["missing"])}
            for row in data["orders"] if row["verdict"] == "待核"
        ],
        "指标": report["metrics"],
    }
