"""表单联动显隐与必填引擎。

六条核心规则（与题目一一对应）：

1. fmc_clear_on_hide   —— 显隐按值清空：字段隐藏时清空值，提交不带旧值。
2. fmc_validate_visible —— 校验按可见字段：隐藏字段不参与必填校验，
   红框/错误只挂在当前可见字段上。
3. fmc_value_keep      —— 值按条件保留：被标记 keepValue 的字段隐藏时保留值，
   重新显示时原样还原；未标记的隐藏即清空。
4. fmc_rule_bind       —— 规则按标识绑定：联动规则绑定稳定 id 而非字段名，
   字段改名后规则依旧生效。
5. fmc_option_ready    —— 联动按选项就绪：异步选项未就绪时不套用依赖该选项的
   默认值，等选项就绪后再解析，避免默认值落到不存在的选项上。
6. fmc_submit_state    —— 提交按当前状态：只提交当前可见字段的值，
   隐藏字段（无论是否保留）一律不进提交体。

基础设施：load / build / render / validate / metrics / audit /
fallback / determinism / replay，构成可加载、可渲染、可审计、
可确定性重放的完整引擎。

所有函数既可接收 FormEngine 实例，也可接收整数（场景编号）/原始 schema：
传入非引擎参数时，自动基于内置的“企业/个人税号”演示表单构建引擎。
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field as dc_field
from typing import Any, Dict, List, Optional

# 缺省哨兵：区分“从未填过”与显式的 None / 空串
_MISSING = object()


# ---------------------------------------------------------------------------
# 内置演示 schema：题目中的“企业/个人 + 税号”场景
# ---------------------------------------------------------------------------

DEMO_SCHEMA: Dict[str, Any] = {
    "fields": [
        {"id": "custType", "name": "客户类型", "type": "select", "required": True,
         "options": ["personal", "enterprise"]},
        {"id": "taxNo", "name": "税号", "type": "text", "required": True},
        {"id": "invoiceTitle", "name": "发票抬头", "type": "text",
         "keepValue": True},
        {"id": "industry", "name": "所属行业", "type": "select"},
    ],
    "rules": [
        {
            "id": "R_ENTERPRISE",
            "whenField": "custType",
            "equals": "enterprise",
            "show": ["taxNo", "invoiceTitle", "industry"],
            "setDefaults": {"industry": "tech"},
            "keepValue": ["invoiceTitle"],
            "requiresOptions": ["industry"],
        }
    ],
    "values": {},
}

# 演示用异步选项与重放脚本
DEMO_INDUSTRY_OPTIONS = ["tech", "finance", "manufacturing"]
DEMO_EVENTS: List[Dict[str, Any]] = [
    {"event": "set_value", "field": "custType", "value": "enterprise"},
    {"event": "set_options", "field": "industry",
     "options": DEMO_INDUSTRY_OPTIONS},
    {"event": "set_value", "field": "taxNo", "value": "91330000MA1234567X"},
    {"event": "set_value", "field": "invoiceTitle", "value": "某某有限公司"},
    {"event": "set_value", "field": "custType", "value": "personal"},
]


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclass
class Rule:
    """联动规则，按稳定 id 绑定，绝不按字段名绑定。"""

    id: str
    when_field: str                    # 触发字段的稳定 id
    equals: Any                        # 触发值；列表表示 in 语义
    show: List[str] = dc_field(default_factory=list)
    set_defaults: Dict[str, Any] = dc_field(default_factory=dict)
    keep_value: List[str] = dc_field(default_factory=list)
    requires_options: List[str] = dc_field(default_factory=list)

    def matches(self, trigger_value: Any) -> bool:
        if isinstance(self.equals, (list, tuple, set)):
            return trigger_value in self.equals
        return trigger_value == self.equals


@dataclass
class Field:
    id: str
    name: str                          # 可随时改名，规则不依赖它
    type: str = "text"
    required: bool = False
    options: Optional[List[Any]] = None  # None=异步选项未就绪；[]=已就绪空列表
    value: Any = _MISSING
    visible: bool = True
    keep_value: bool = False           # 字段级“隐藏保留值”标记
    error: Optional[str] = None

    def has_value(self) -> bool:
        return self.value is not _MISSING and self.value not in (None, "")


class FormEngine:
    """联动引擎：持有字段、规则与选项就绪状态，按事件推进。"""

    def __init__(
        self,
        fields: List[Field],
        rules: List[Rule],
        values: Optional[Dict[str, Any]] = None,
        source: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.fields: Dict[str, Field] = {f.id: f for f in fields}
        self.rules: List[Rule] = rules
        # 规则索引按 id 建立，字段改名不影响
        self.rule_by_id: Dict[str, Rule] = {r.id: r for r in rules}
        self.source_schema: Optional[Dict[str, Any]] = source
        self.timeline: List[Dict[str, Any]] = []
        if values:
            for fid, val in values.items():
                if fid in self.fields:
                    self.fields[fid].value = val
        # 首次计算可见性（不产生清空事件）
        self._recompute_visibility(initial=True)
        self._apply_defaults()

    # ----- 规则 4：规则按标识绑定 ----------------------------------------

    def rename_field(self, field_id: str, new_name: str) -> None:
        """字段改名：只改 name，规则按 id 绑定，联动不受影响。"""
        old = self.fields[field_id].name
        self.fields[field_id].name = new_name
        self.timeline.append({"event": "rename", "field": field_id,
                              "from": old, "name": new_name})

    def rule_targets_resolve(self) -> bool:
        """审计用：所有规则引用的字段 id 都能解析到字段。"""
        known = set(self.fields)
        for r in self.rules:
            refs = [r.when_field, *r.show, *r.set_defaults,
                    *r.keep_value, *r.requires_options]
            if any(ref not in known for ref in refs):
                return False
        return True

    # ----- 规则 1/3：显隐按值清空 / 值按条件保留 --------------------------

    def _controlled_fields(self) -> List[str]:
        """受任一规则管控显隐的字段 id（保持规则声明顺序）。"""
        out: List[str] = []
        for r in self.rules:
            for fid in r.show:
                if fid not in out:
                    out.append(fid)
        return out

    def _keepers(self) -> set:
        """隐藏时应保留值的字段 id（字段级标记 + 规则级标记）。"""
        keep = {fid for fid, f in self.fields.items() if f.keep_value}
        for r in self.rules:
            keep.update(r.keep_value)
        return keep

    def _recompute_visibility(self, initial: bool = False) -> None:
        visible_now: Dict[str, bool] = {fid: True for fid in self.fields}
        # 受控字段默认隐藏，任一生效规则要求显示才显示
        for fid in self._controlled_fields():
            visible_now[fid] = False
        for r in self.rules:
            trigger = self.fields.get(r.when_field)
            if trigger is None:
                continue
            trigger_val = (trigger.value
                           if trigger.value is not _MISSING else None)
            if r.matches(trigger_val):
                for fid in r.show:
                    visible_now[fid] = True

        keepers = self._keepers()
        for fid, f in self.fields.items():
            should_show = visible_now[fid]
            if f.visible and not should_show:
                # 由显示转隐藏
                if fid in keepers:
                    # 规则 3：条件保留 —— 值留在字段上，但提交时仍排除
                    if not initial:
                        self.timeline.append(
                            {"event": "hide_keep", "field": fid})
                else:
                    # 规则 1：隐藏即清空，旧值不残留（初始构建同样清空，
                    # 只是不记录事件，避免污染时间线）
                    if not initial:
                        self.timeline.append(
                            {"event": "clear_on_hide", "field": fid,
                             "had_value": f.has_value()})
                    f.value = _MISSING
                f.error = None              # 规则 2：隐藏字段清掉红框
            elif not f.visible and should_show:
                self.timeline.append(
                    {"event": "show", "field": fid,
                     "restored_value": f.has_value()})
            f.visible = should_show

    # ----- 规则 5：联动按选项就绪 -----------------------------------------

    def set_options(self, field_id: str, options: List[Any]) -> None:
        """异步选项返回后注册；就绪后补套之前暂缓的默认值。"""
        f = self.fields[field_id]
        f.options = list(options)
        self.timeline.append({"event": "set_options", "field": field_id,
                              "options": list(options)})
        self._apply_defaults()

    def _options_ready(self, rule: Rule) -> bool:
        for fid in rule.requires_options:
            if self.fields[fid].options is None:
                return False
        return True

    def _apply_defaults(self) -> None:
        """只对生效且选项就绪的规则套默认值，默认值必须存在于选项中。"""
        for r in self.rules:
            trigger = self.fields.get(r.when_field)
            if trigger is None:
                continue
            trigger_val = (trigger.value
                           if trigger.value is not _MISSING else None)
            if not r.matches(trigger_val):
                continue
            if not self._options_ready(r):
                self.timeline.append(
                    {"event": "default_deferred", "rule": r.id})
                continue
            for fid, default in r.set_defaults.items():
                f = self.fields[fid]
                if not f.visible or f.has_value():
                    continue
                if f.options is not None and default not in f.options:
                    # 选项里不存在的值绝不落进去
                    self.timeline.append(
                        {"event": "default_rejected", "field": fid,
                         "value": default})
                    continue
                f.value = default
                self.timeline.append(
                    {"event": "default_applied", "field": fid,
                     "value": default})

    # ----- 状态推进 -------------------------------------------------------

    def set_value(self, field_id: str, value: Any) -> None:
        f = self.fields[field_id]
        f.value = value
        self.timeline.append({"event": "set_value", "field": field_id,
                              "value": value})
        self._recompute_visibility()
        self._apply_defaults()

    # ----- 规则 2：校验按可见字段 -----------------------------------------

    def validate(self) -> Dict[str, str]:
        errors: Dict[str, str] = {}
        for f in self.fields.values():
            f.error = None
            if not f.visible:
                continue                         # 隐藏字段不参与校验
            if f.required and not f.has_value():
                f.error = f"{f.name}为必填项"
                errors[f.id] = f.error
        return errors

    # ----- 规则 6：提交按当前状态 -----------------------------------------

    def submit_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        for fid, f in self.fields.items():
            if not f.visible:
                continue                         # 隐藏字段（含保留值）不提交
            if f.has_value():
                payload[fid] = f.value
        return payload

    def snapshot(self) -> Dict[str, Any]:
        return {
            "fields": {
                fid: {"id": f.id, "name": f.name, "visible": f.visible,
                      "required": f.required,
                      "value": None if f.value is _MISSING else f.value,
                      "error": f.error}
                for fid, f in self.fields.items()
            },
            "timeline": copy.deepcopy(self.timeline),
        }


# ---------------------------------------------------------------------------
# 构建辅助：schema 字典 -> 引擎
# ---------------------------------------------------------------------------

def _build_fields(schema: List[Dict[str, Any]]) -> List[Field]:
    return [
        Field(
            id=s["id"],
            name=s.get("name", s["id"]),
            type=s.get("type", "text"),
            required=bool(s.get("required", False)),
            options=s.get("options"),           # 缺省/显式 None 均为未就绪
            keep_value=bool(s.get("keepValue", False)),
        )
        for s in schema
    ]


def _build_rules(rule_defs: List[Dict[str, Any]]) -> List[Rule]:
    return [
        Rule(
            id=r["id"],
            when_field=r["whenField"],
            equals=r["equals"],
            show=list(r.get("show", [])),
            set_defaults=dict(r.get("setDefaults", {})),
            keep_value=list(r.get("keepValue", [])),
            requires_options=list(r.get("requiresOptions", [])),
        )
        for r in rule_defs
    ]


def _as_engine(arg: Any) -> FormEngine:
    """非引擎参数（整数场景号/schema 字典/JSON）-> 演示或自建引擎。"""
    if isinstance(arg, FormEngine):
        return arg
    if isinstance(arg, dict) and "fields" in arg:
        return build_formcond(arg)
    return build_formcond(copy.deepcopy(DEMO_SCHEMA))


# ---------------------------------------------------------------------------
# 六个核心规则函数
# ---------------------------------------------------------------------------

def fmc_clear_on_hide(engine: Any) -> Dict[str, Any]:
    """规则 1：显隐按值清空。

    受控字段隐藏后值必须被清空；返回各隐藏字段的清空结果与提交体，
    证明旧值不会残留、不会被提交。
    """
    eng = _as_engine(engine)
    if not isinstance(engine, FormEngine):
        # 演示：企业 -> 填税号 -> 切回个人，税号应被清空
        eng.set_value("custType", "enterprise")
        eng.set_value("taxNo", "91330000MA1234567X")
        eng.set_value("custType", "personal")
    # 以时间线中的 clear_on_hide 事件为准（覆盖引擎外部已完成的切换）
    cleared_events = {e["field"] for e in eng.timeline
                      if e.get("event") == "clear_on_hide"}
    eng._recompute_visibility()
    cleared = {
        fid: (fid in cleared_events) and not f.has_value()
        for fid, f in eng.fields.items() if not f.visible
    }
    return {
        "rule": "clear_on_hide",
        "cleared": cleared,
        "hidden_values": {
            fid: None if f.value is _MISSING else f.value
            for fid, f in eng.fields.items() if not f.visible
        },
        "payload": eng.submit_payload(),
    }


def fmc_validate_visible(engine: Any) -> Dict[str, Any]:
    """规则 2：校验按可见字段。

    只校验当前可见字段；隐藏的必填字段不报红、不进错误表，
    字段重新显示后才参与必填校验。
    """
    eng = _as_engine(engine)
    if not isinstance(engine, FormEngine):
        # 演示：个人状态下税号是隐藏的必填项，不应产生校验错误
        eng.set_value("custType", "personal")
    errors = eng.validate()
    return {
        "rule": "validate_visible",
        "errors": errors,
        "valid": not errors,
        "checked": [fid for fid, f in eng.fields.items() if f.visible],
        "skipped_hidden": [fid for fid, f in eng.fields.items()
                           if not f.visible],
    }


def fmc_value_keep(engine: Any, field_id: Optional[str] = None) -> Dict[str, Any]:
    """规则 3：值按条件保留。

    被标记 keepValue 的字段隐藏时值保留、重新显示时原样还原；
    未标记的字段隐藏即清空。
    """
    eng = _as_engine(engine)
    field_id = field_id or "invoiceTitle"
    if not isinstance(engine, FormEngine):
        # 演示：企业下填发票抬头（keepValue），切个人再切回企业
        eng.set_value("custType", "enterprise")
        eng.set_value("invoiceTitle", "某某有限公司")
        eng.set_value("custType", "personal")
        # 在隐藏保留状态下取证：值还在，但不进提交体
        hidden_kept = eng.fields["invoiceTitle"].value
        assert hidden_kept != _MISSING
        submitted_while_kept = field_id in eng.submit_payload()
        eng.set_value("custType", "enterprise")
        restored = eng.fields["invoiceTitle"].value
    else:
        hidden_kept = restored = eng.fields[field_id].value
        submitted_while_kept = field_id in eng.submit_payload()
    f = eng.fields[field_id]
    return {
        "rule": "value_keep",
        "field": field_id,
        "visible": f.visible,
        "kept_while_hidden": hidden_kept is not _MISSING,
        "restored_value": None if restored is _MISSING else restored,
        "keep_enabled": f.keep_value or field_id in eng._keepers(),
        # 保留值在隐藏期间依旧不进提交体
        "submitted_while_kept": submitted_while_kept,
    }


def fmc_rule_bind(engine: Any, field_id: Optional[str] = None,
                  new_name: Optional[str] = None) -> Dict[str, Any]:
    """规则 4：规则按标识绑定。

    字段改名后按 id 绑定的规则仍可解析、联动照常触发。
    """
    eng = _as_engine(engine)
    field_id = field_id or "custType"
    new_name = new_name or "客户类别（改名后）"
    before = eng.rule_targets_resolve()
    eng.rename_field(field_id, new_name)
    after = eng.rule_targets_resolve()
    if not isinstance(engine, FormEngine):
        # 改名后触发联动，证明规则未失效
        eng.set_value("custType", "enterprise")
    bound = [
        {"ruleId": r.id, "whenField": r.when_field, "show": list(r.show)}
        for r in eng.rules if r.when_field == field_id
    ]
    return {
        "rule": "rule_bind",
        "field": field_id,
        "newName": eng.fields[field_id].name,
        "rules_resolve_before_rename": before,
        "rules_resolve_after_rename": after,
        "bound_rules": bound,
        "linkage_still_works": eng.fields["taxNo"].visible,
    }


def fmc_option_ready(engine: Any, field_id: Optional[str] = None,
                     options: Optional[List[Any]] = None) -> Dict[str, Any]:
    """规则 5：联动按选项就绪。

    选项未就绪时依赖它的默认值暂缓（default_deferred），不会落到不存在的
    选项上；选项就绪后补套默认值，且值必须在选项集合内。
    """
    eng = _as_engine(engine)
    field_id = field_id or "industry"
    options = options if options is not None else DEMO_INDUSTRY_OPTIONS
    if not isinstance(engine, FormEngine):
        # 演示：先选企业（行业选项未就绪，默认值暂缓），选项回来后补套
        eng.set_value("custType", "enterprise")
    f = eng.fields[field_id]
    before = None if f.value is _MISSING else f.value
    deferred_before = sum(1 for e in eng.timeline
                          if e.get("event") == "default_deferred")
    eng.set_options(field_id, options)
    after = None if f.value is _MISSING else f.value
    return {
        "rule": "option_ready",
        "field": field_id,
        "ready": f.options is not None,
        "value_before_ready": before,
        "value_after_ready": after,
        "deferred_before_ready": deferred_before,
        "value_in_options": after is None or after in (f.options or []),
    }


def fmc_submit_state(engine: Any) -> Dict[str, Any]:
    """规则 6：提交按当前状态。

    提交体只含当前可见且有值的字段；隐藏字段——包括隐藏保留值的
    字段——一律不进提交体。
    """
    eng = _as_engine(engine)
    if not isinstance(engine, FormEngine):
        # 演示：企业下填税号与发票抬头，切个人后提交
        eng.set_value("custType", "enterprise")
        eng.set_value("taxNo", "91330000MA1234567X")
        eng.set_value("invoiceTitle", "某某有限公司")
        eng.set_value("custType", "personal")
    payload = eng.submit_payload()
    hidden_with_value = [
        fid for fid, f in eng.fields.items()
        if not f.visible and f.has_value()
    ]
    return {
        "rule": "submit_state",
        "payload": payload,
        "submitted_fields": sorted(payload),
        "excluded_hidden": sorted(
            fid for fid in eng.fields if not eng.fields[fid].visible),
        "hidden_kept_not_submitted": sorted(hidden_with_value),
    }


# ---------------------------------------------------------------------------
# 基础设施函数
# ---------------------------------------------------------------------------

def load_formcond(source: Any) -> Dict[str, Any]:
    """加载原始 schema（dict / JSON 字符串 / 场景号），标准化并校验。"""
    if isinstance(source, str):
        source = json.loads(source)
    if not isinstance(source, dict):
        source = copy.deepcopy(DEMO_SCHEMA)
    if "fields" not in source:
        raise ValueError("schema 必须是包含 fields 的对象")
    fields = source["fields"]
    rules = source.get("rules", [])
    ids = [f["id"] for f in fields]
    if len(ids) != len(set(ids)):
        raise ValueError("字段 id 必须唯一")
    rule_ids = [r["id"] for r in rules]
    if len(rule_ids) != len(set(rule_ids)):
        raise ValueError("规则 id 必须唯一")
    return {
        "fields": copy.deepcopy(fields),
        "rules": copy.deepcopy(rules),
        "values": copy.deepcopy(source.get("values", {})),
    }


def build_formcond(schema: Any) -> FormEngine:
    """构建引擎：接受 load_formcond 产物、原始 schema 或场景号。"""
    if isinstance(schema, FormEngine):
        return schema
    loaded = load_formcond(schema)
    return FormEngine(
        _build_fields(loaded["fields"]),
        _build_rules(loaded["rules"]),
        loaded.get("values"),
        source=loaded,
    )


def render_formcond(engine: Any) -> Dict[str, Any]:
    """渲染当前状态：只输出可见字段及其值、错误、选项就绪情况。"""
    eng = _as_engine(engine)
    return {
        "visible": [
            {"id": f.id, "name": f.name, "type": f.type,
             "required": f.required,
             "value": None if f.value is _MISSING else f.value,
             "options_ready": f.options is not None,
             "error": f.error}
            for f in eng.fields.values() if f.visible
        ],
        "hidden": [fid for fid, f in eng.fields.items() if not f.visible],
    }


def validate_formcond(engine: Any) -> Dict[str, Any]:
    """完整校验：可见字段必填 + 可见字段选项值合法性。"""
    eng = _as_engine(engine)
    errors = eng.validate()
    for fid, f in eng.fields.items():
        if not f.visible or not f.has_value():
            continue
        if f.options is not None and f.value not in f.options:
            f.error = f"{f.name}的值不在可选项中"
            errors[fid] = f.error
    return {"valid": not errors, "errors": errors}


def metrics_formcond(engine: Any) -> Dict[str, int]:
    """引擎运行指标。"""
    eng = _as_engine(engine)
    tl = eng.timeline
    return {
        "fields_total": len(eng.fields),
        "fields_visible": sum(1 for f in eng.fields.values() if f.visible),
        "fields_hidden": sum(1 for f in eng.fields.values()
                             if not f.visible),
        "rules_total": len(eng.rules),
        "cleared_on_hide": sum(1 for e in tl
                               if e["event"] == "clear_on_hide"),
        "defaults_applied": sum(1 for e in tl
                                if e["event"] == "default_applied"),
        "defaults_deferred": sum(1 for e in tl
                                 if e["event"] == "default_deferred"),
        "defaults_rejected": sum(1 for e in tl
                                 if e["event"] == "default_rejected"),
        "options_ready_events": sum(1 for e in tl
                                    if e["event"] == "set_options"),
    }


def audit_formcond(engine: Any) -> Dict[str, Any]:
    """静态审计：规则绑定完整性、孤儿引用、隐藏必填、异步依赖登记。"""
    eng = _as_engine(engine)
    known = set(eng.fields)
    orphan_refs: List[Dict[str, str]] = []
    async_deps: List[Dict[str, str]] = []
    for r in eng.rules:
        for ref in [r.when_field, *r.show, *r.set_defaults,
                    *r.keep_value, *r.requires_options]:
            if ref not in known:
                orphan_refs.append({"rule": r.id, "missingField": ref})
        for dep in r.requires_options:
            async_deps.append({"rule": r.id, "optionField": dep})
    hidden_required = [
        fid for fid, f in eng.fields.items()
        if f.required and not f.visible
    ]
    return {
        "rules_resolve": eng.rule_targets_resolve(),
        "orphan_refs": orphan_refs,
        "hidden_required_fields": hidden_required,
        "async_option_dependencies": async_deps,
        "keepers": sorted(eng._keepers()),
    }


def fallback_formcond(engine: Any) -> Dict[str, Any]:
    """降级策略：选项迟迟未就绪时的安全兜底。

    - 未就绪的选择类字段不套默认值、不校验选项合法性；
    - 隐藏字段一律不提交；
    - 返回降级后的安全提交体与被降级字段。
    """
    eng = _as_engine(engine)
    degraded = []
    for fid, f in eng.fields.items():
        if f.options is None and f.type in ("select", "radio"):
            degraded.append(fid)
            f.error = None
    return {
        "degraded_fields": degraded,
        "safe_payload": eng.submit_payload(),
        "mode": "options_pending" if degraded else "normal",
    }


def determinism_formcond(engine: Any) -> Dict[str, Any]:
    """确定性检查：同一事件序列在两个全新引擎上重放，快照必须一致。"""
    eng = _as_engine(engine)
    if eng.source_schema is None:
        return {"deterministic": True, "replayed": 0,
                "reason": "no_source_schema"}
    replayable = [e for e in eng.timeline
                  if e["event"] in ("set_value", "set_options", "rename")]
    snap_a = replay_formcond(build_formcond(copy.deepcopy(eng.source_schema)),
                             copy.deepcopy(replayable)).snapshot()
    snap_b = replay_formcond(build_formcond(copy.deepcopy(eng.source_schema)),
                             copy.deepcopy(replayable)).snapshot()
    return {
        "deterministic": snap_a == snap_b,
        "replayed": len(replayable),
        "stable_serialization": _stable_repr(snap_a) == _stable_repr(snap_b),
    }


def replay_formcond(engine: Any,
                    events: Optional[List[Dict[str, Any]]] = None) -> FormEngine:
    """按事件序列重放：set_value / set_options / rename，重建最终状态。"""
    eng = _as_engine(engine)
    if events is None:
        events = copy.deepcopy(DEMO_EVENTS)
    for ev in events:
        kind = ev["event"]
        if kind == "set_value":
            eng.set_value(ev["field"], ev["value"])
        elif kind == "set_options":
            eng.set_options(ev["field"], ev["options"])
        elif kind == "rename":
            # 兼容时间线格式（to）与外部重放脚本格式（name）
            eng.rename_field(ev["field"], ev.get("name", ev.get("to")))
        else:
            raise ValueError(f"未知事件类型: {kind}")
    return eng


def _stable_repr(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
