"""Normalize each model before rendering OpenCode variants."""
from typing import NamedTuple


DEFAULT_LEVELS = ("off", "low", "medium", "xhigh")


class Model(NamedTuple):
    name: str
    levels: tuple
    limits: dict
    uses_defaults: bool


def valid_id(value):
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and value.isprintable() and not any(t in value for t in ("#", "{env:", "{file:", "${")))


def require_complete(page, source):
    if page.get("has_more") or page.get("next"):
        raise ValueError(f"{source} 返回了分页结果，无法用单页覆盖完整模型列表。")


def index_models(page, source, field):
    rows = page.get(field)
    if not isinstance(rows, list):
        raise ValueError(f"{source}.{field} 缺少模型列表。")
    if "model_count" in page:
        count = page["model_count"]
        if type(count) is not int or count != len(rows):
            raise ValueError(f"{source} 的 model_count 与实际 {len(rows)} 条记录不符。")
    indexed = {}
    for index, row in enumerate(rows):
        model = row.get("id") if isinstance(row, dict) else None
        if not valid_id(model):
            raise ValueError(f"{source}.{field}[{index}].id 无效。")
        if model in indexed:
            raise ValueError(f"{source}.{field}[{index}].id 重复：{model!r}。")
        indexed[model] = row
    return indexed


def reported_levels(row, source):
    field = f"{source}：模型 {row['id']} 的 reasoning_levels"
    if "reasoning_levels" not in row:
        raise ValueError(f"{field} 字段缺失，无法确认档位。")
    levels = row["reasoning_levels"]
    if not isinstance(levels, list):
        raise ValueError(f"{field} 应为数组。")
    seen = set()
    for level in levels:
        if not valid_id(level) or level.startswith("*") or level in seen:
            raise ValueError(f"{field} 含有无效或重复的档位。")
        seen.add(level)
    return tuple(levels)


def status_details(server, visible, missing):
    status = server.get("/v1/models/status", optional=True)
    if status is None:
        return {}
    require_complete(status, "/v1/models/status")
    # Some servers route this path to /v1/models/{id}.
    if status.get("object") == "model" and status.get("id") == "status" and "status" in visible:
        return {}
    details = index_models(status, "/v1/models/status", "models")
    absent = missing - details.keys()
    if absent:
        raise ValueError("/v1/models/status 缺少模型状态：" + ", ".join(sorted(absent)))
    unlisted = [model for model in details.keys() - visible.keys()
                if not (details[model].get("is_hidden") is True or details[model].get("is_helper") is True)]
    if unlisted:
        raise ValueError("/v1/models 未列出状态接口中的可见模型：" + ", ".join(sorted(unlisted)))
    return details


def normalize_model(card, levels, detail):
    # None means missing. An explicitly empty array always uses local defaults.
    needs_status = levels is None
    if needs_status:
        levels = reported_levels(detail, "/v1/models/status") if detail else ()
    elif "reasoning_levels" in detail:
        if set(levels) != set(reported_levels(detail, "/v1/models/status")):
            raise ValueError(f"{card['id']} 的模型列表和状态接口返回了不同的思考档位。")
    limits = {}
    for field, key in (("context", "max_model_len"), ("output", "max_tokens")):
        value = card.get(key)
        # A lookup triggered by another model must not change this model's limits.
        if needs_status and value is None:
            value = detail.get(key)
        if type(value) is int and value > 0:
            limits[field] = value
    # Keep provenance separate: a service can explicitly advertise DEFAULT_LEVELS.
    return Model(card["id"], levels or DEFAULT_LEVELS, limits, uses_defaults=not levels)


def render_model(model):
    variants = []
    for level in model.levels:
        body = {"enable_thinking": level != "off"}
        if level not in ("off", "on"):
            body["reasoning_effort"] = level
        variants.append({"id": level, "body": body})
    entry = {
        "name": model.name,
        "capabilities": {"reasoning": {"supported": True}},
        "variants": variants,
    }
    if model.limits:
        entry["limit"] = model.limits
    return entry


def inventory(server):
    public = server.get("/v1/models")
    if public.get("object") != "list":
        raise ValueError("/v1/models 响应的 object 字段不是 list。")
    require_complete(public, "/v1/models")
    visible = index_models(public, "/v1/models", "data")
    if not visible:
        raise ValueError("服务返回的模型列表为空，请检查服务是否已加载模型。")
    inline = {}
    for model, card in visible.items():
        if card.get("object") != "model":
            raise ValueError(f"/v1/models.data：{model} 的 object 字段不是 model。")
        if "reasoning_levels" in card:
            inline[model] = reported_levels(card, "/v1/models")
    missing = visible.keys() - inline.keys()
    details = status_details(server, visible, missing) if missing else {}
    return [
        normalize_model(card, inline.get(name), details.get(name, {}))
        for name, card in visible.items()
    ]
