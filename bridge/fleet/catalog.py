"""每个工具的模型目录、默认模型 / effort、会话级覆盖（产品定义 §5.4）。

- 模型列表（1.16.0）动态查工具自己的上游 `GET …/models`：
  Claude 用 `~/.claude/settings.json` 的 `env.ANTHROPIC_BASE_URL` + key；
  Codex 用 `~/.codex/config.toml` 里当前 `model_provider` 的 `base_url` + token（没有就用 `auth.json`）。
  查到就写进本地缓存文件（`models_cache.json`）；上游查不到 ⇒ 用缓存 ⇒ 再退到本机配置
  （Claude 的 `modelPicker.options`、Codex 的 `model_catalog_json`）⇒ 最后内置兜底列表，保证菜单不空。
- 查到的名字按提供商归类再合并（`curate`）：Claude、OpenAI 各取前 6 个，其他家各最多 2 个；
  图像模型、档位别名（`-high` / `-latest`…）、来历不明的路由名不进列表。
- 内存缓存 60 秒；过期后先返回旧列表、后台去刷新（飞书卡片回调 3 秒内要回话，不能等上游）。
- 默认模型按工具分别存；会话级覆盖按 `tool:sid` 存，从下一轮生效，不影响默认。
- 落盘：临时文件 + `os.replace()`，读失败一律当没设过。
- 这里不 import policy（policy 反过来用这里的列表扩白名单）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger("feishu-bridge.catalog")

TOOLS = ("claude", "codex", "opencode")
LABELS = {"claude": "Claude", "codex": "Codex", "opencode": "opencode"}
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORTS = ("low", "medium", "high", "xhigh")
EFFORT_LABELS = {"low": "低", "medium": "中", "high": "高", "xhigh": "很高", "max": "最高", "ultra": "极限",
                 "minimal": "最低", "none": "关"}
FALLBACK = {
    "claude": ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-opus-5"),
    "codex": ("gpt-6-sol", "gpt-6-luna", "gpt-6-astra", "gpt-5.5"),
    # opencode 的模型是 `provider/model` 全名，列表由它自己的 `opencode models` 给；这里只放两三个常见的兜底。
    "opencode": ("cpa-gui/gpt-5.6-luna",),
}
MAX_LIST = 12
CACHE_SEC = 60.0
FETCH_TIMEOUT_SEC = 3.0
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")
_EFFORT_RE = re.compile(r"^[a-z]{2,10}$")


def safe_name(name: object) -> bool:
    return isinstance(name, str) and bool(_NAME_RE.match(name))


# 提供商：(名字, 正则, 档位排序, 最多几个)。正则第 1 组是版本号，第 2 组是档位（可空）。
# 排序：版本号新的在前，同版本按档位表的顺序；表里没有的档位不收（挡住 -high / -latest 之类的别名）。
PROVIDERS = (
    ("anthropic", re.compile(r"^claude-(?:(opus|sonnet|haiku)-)(\d+(?:-\d+)?)$"), None, 6),
    ("openai", re.compile(r"^gpt-(\d+(?:\.\d+)?)(?:-(terra|astra|sol|luna))?$"), ("terra", "astra", "sol", "luna", ""), 6),
    ("google", re.compile(r"^gemini-(\d+(?:\.\d+)?)-(pro|flash|flash-lite)$"), ("pro", "flash", "flash-lite"), 2),
    ("xai", re.compile(r"^grok-(\d+(?:\.\d+)?)()$"), ("",), 2),
    ("zhipu", re.compile(r"^glm-(\d+(?:\.\d+)?)(?:-(flash))?$"), ("", "flash"), 2),
    ("deepseek", re.compile(r"^deepseek-v(\d+(?:\.\d+)?)(?:-(flash))?$"), ("", "flash"), 2),
    ("moonshot", re.compile(r"^kimi-k(\d+(?:\.\d+)?)(?:-(code))?$"), ("", "code"), 2),
    ("qwen", re.compile(r"^qwen(\d+(?:\.\d+)?)-(coder-next|coder)$"), ("coder-next", "coder"), 2),
    ("cursor", re.compile(r"^composer-(\d+(?:\.\d+)?)(?:-(fast))?$"), ("", "fast"), 2),
)
_CLAUDE_TIERS = ("opus", "sonnet", "haiku")


def _version(text: str) -> tuple:
    """「6.2」「5-5」⇒ 定长元组，小数位按十进制比（grok-4.20 = 4.2，排在 4.3 后面）。"""
    parts = [p for p in re.split(r"[.-]", text) if p.isdigit()] or ["0"]
    out = [float(parts[0])] + [float("0." + p) for p in parts[1:3]]
    return tuple(out + [0.0] * (3 - len(out)))


def curate(ids) -> tuple:
    """上游给的模型名 ⇒ 按提供商归类、排序、截断后合并的总列表（顺序即 PROVIDERS 的顺序）。"""
    groups: dict = {}
    for name in dict.fromkeys(i for i in ids or () if safe_name(i)):
        for key, regex, tiers, _ in PROVIDERS:
            hit = regex.match(name)
            if not hit:
                continue
            if key == "anthropic":
                tier, ver = hit.group(1), hit.group(2)
                rank = _CLAUDE_TIERS.index(tier)
            else:
                ver, tier = hit.group(1), hit.group(2) or ""
                if tier not in tiers:
                    break
                rank = tiers.index(tier)
            groups.setdefault(key, []).append((tuple(-v for v in _version(ver)), rank, name))
            break
    out: list = []
    for key, _, _, limit in PROVIDERS:
        out += [name for _, _, name in sorted(groups.get(key, []))[:limit]]
    return tuple(out)


def _http_model_ids(url: str, token: str, timeout: float = FETCH_TIMEOUT_SEC) -> list:
    """`GET url`（OpenAI / Anthropic 两种 /models 都是 `{"data": [{"id": …}]}`）⇒ 模型名列表。"""
    import urllib.request

    # 只带 Bearer：cpa-gui 见到 anthropic-version 头会改回另一套（名字被改写过的）列表；网关两种头结果一样
    headers = {"Authorization": f"Bearer {token}"}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
        data = json.load(resp)
    rows = (data.get("data") or data.get("models") or []) if isinstance(data, dict) else data
    ids = [row.get("id") if isinstance(row, dict) else row for row in rows or []]
    return [i for i in ids if isinstance(i, str)]


@dataclass(frozen=True)
class ModelInfo:
    name: str
    efforts: tuple = DEFAULT_EFFORTS
    default_effort: str = ""


LIVE_TOOLS = ("claude", "codex")


class Catalog:
    """每个工具的模型目录。动态查上游，查到的落本地缓存文件，查不到用缓存；内存缓存 60 秒。"""

    def __init__(self, claude_settings: str = "~/.claude/settings.json", codex_home: str = "~/.codex",
                 now: Optional[Callable[[], float]] = None, cache_path: str = "",
                 fetch: Optional[Callable[[str], list]] = None, background: bool = True) -> None:
        import time

        self._claude = os.path.expanduser(claude_settings)
        self._codex_home = os.path.expanduser(codex_home)
        self._now = now or time.time
        self._cache: dict = {}
        self._lock = threading.Lock()
        self._cache_path = os.path.expanduser(cache_path) if cache_path else ""
        self._fetch = fetch or self._fetch_upstream
        self._background = background
        self._refreshing: set = set()
        self.source: dict = {}  # tool ⇒ live / cache / config / builtin（诊断用）

    def models(self, tool: str) -> tuple:
        with self._lock:
            hit = self._cache.get(tool)
        if hit and self._now() - hit[0] < CACHE_SEC:
            return hit[1]
        if hit is None and tool in LIVE_TOOLS:
            # 刚启动：有落盘缓存就先用它（不等网络），后台去查上游
            cached = self._from_disk(tool)
            if cached:
                self._store(tool, cached, "cache")
                hit = self._cache.get(tool)
        if hit is not None and tool in LIVE_TOOLS and self._background:
            self._refresh_async(tool)
            return hit[1]
        return self._refresh(tool)

    def _store(self, tool: str, got: tuple, source: str) -> None:
        with self._lock:
            self._cache[tool] = (self._now(), got)
            self.source[tool] = source

    def _refresh_async(self, tool: str) -> None:
        with self._lock:
            if tool in self._refreshing:
                return
            self._refreshing.add(tool)
            old = self._cache.get(tool)
            if old is not None:  # 刷新期间别再触发
                self._cache[tool] = (self._now(), old[1])

        def run() -> None:
            try:
                self._refresh(tool)
            finally:
                with self._lock:
                    self._refreshing.discard(tool)

        threading.Thread(target=run, name=f"catalog-{tool}", daemon=True).start()

    def _refresh(self, tool: str) -> tuple:
        got, source = (), "builtin"
        if tool in LIVE_TOOLS:
            got, source = self._live(tool), "live"
            if not got:
                got, source = self._from_disk(tool), "cache"
        if not got:
            source = "config"
            try:
                got = self._read(tool)
            except OSError as exc:
                logger.info("读不到模型目录，用内置列表 tool=%s：%s", tool, type(exc).__name__)
                got = ()
            except Exception:  # noqa: BLE001 —— 配置坏了也要有菜单
                logger.exception("读模型目录失败 tool=%s", tool)
                got = ()
            if got and tool in LIVE_TOOLS:
                got = self._with_efforts(tool, curate(m.name for m in got))
        if not got:
            source = "builtin"
            got = tuple(ModelInfo(n, CLAUDE_EFFORTS if tool == "claude" else DEFAULT_EFFORTS)
                        for n in FALLBACK.get(tool, ()))
        self._store(tool, got, source)
        return got

    # ---- 上游 ----

    def _live(self, tool: str) -> tuple:
        try:
            ids = [i for i in self._fetch(tool) or () if safe_name(i)]
        except Exception as exc:  # noqa: BLE001 —— 网络 / 鉴权 / 格式，一律退到缓存
            logger.info("查上游模型列表失败 tool=%s：%s", tool, type(exc).__name__)
            return ()
        names = curate(ids)
        if not names:
            logger.info("上游模型列表里没有认得的模型 tool=%s（共 %d 个）", tool, len(ids))
            return ()
        self._to_disk(tool, ids)
        return self._with_efforts(tool, names)

    def _fetch_upstream(self, tool: str) -> list:
        url, token = self.upstream(tool)
        if not url or not token:
            raise LookupError("没有上游地址或 key")
        return _http_model_ids(url, token)

    def upstream(self, tool: str) -> tuple:
        """(查模型列表的 URL, key)；读不到返回空串。key 只用来发请求，不落日志。"""
        if tool == "claude":
            with open(self._claude, encoding="utf-8") as handle:
                data = json.load(handle)
            env = (data.get("env") or {}) if isinstance(data, dict) else {}
            base = env.get("ANTHROPIC_BASE_URL") or os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
            token = (env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")
                     or os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY") or "")
            base = str(base).rstrip("/")
            url = (base if base.endswith("/v1") else base + "/v1") + "/models?limit=1000"
            return url, str(token)
        if tool == "codex":
            import tomllib

            with open(os.path.join(self._codex_home, "config.toml"), "rb") as handle:
                cfg = tomllib.load(handle)
            provider = (cfg.get("model_providers") or {}).get(cfg.get("model_provider") or "") or {}
            base = provider.get("base_url") or cfg.get("openai_base_url") or "https://api.openai.com/v1"
            token = provider.get("experimental_bearer_token") or ""
            if not token and provider.get("env_key"):
                token = os.environ.get(provider["env_key"], "")
            if not token:
                try:
                    with open(os.path.join(self._codex_home, "auth.json"), encoding="utf-8") as handle:
                        token = (json.load(handle) or {}).get("OPENAI_API_KEY") or ""
                except (OSError, ValueError):
                    token = ""
            return str(base).rstrip("/") + "/models", str(token)
        return "", ""

    # ---- 落盘缓存（存上游原始名单，归类规则改了也能重算）----

    def _from_disk(self, tool: str) -> tuple:
        if not self._cache_path:
            return ()
        try:
            with open(self._cache_path, encoding="utf-8") as handle:
                row = (json.load(handle) or {}).get(tool) or {}
            ids = [i for i in row.get("ids") or () if safe_name(i)]
        except (OSError, ValueError, AttributeError):
            return ()
        names = curate(ids)
        return self._with_efforts(tool, names) if names else ()

    def _to_disk(self, tool: str, ids: list) -> None:
        if not self._cache_path:
            return
        with self._lock:
            try:
                with open(self._cache_path, encoding="utf-8") as handle:
                    data = json.load(handle)
                data = data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                data = {}
            data[tool] = {"at": int(self._now()), "ids": list(ids)}
            try:
                directory = os.path.dirname(self._cache_path) or None
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as tmp:
                    json.dump(data, tmp, ensure_ascii=False)
                    tmp_path = tmp.name
                os.replace(tmp_path, self._cache_path)
            except OSError:
                logger.exception("模型列表缓存落盘失败")

    def _with_efforts(self, tool: str, names) -> tuple:
        """Claude 一律 CLAUDE_EFFORTS；Codex 的档位从 model_catalog_json 里同名那条读，没有就默认档。"""
        if tool != "codex":
            return tuple(ModelInfo(n, CLAUDE_EFFORTS) for n in names)
        known = {}
        try:
            known = {m.name: m for m in self._read_codex(visible_only=False)}
        except Exception:  # noqa: BLE001
            known = {}
        return tuple(known.get(n) or ModelInfo(n, DEFAULT_EFFORTS) for n in names)

    def names(self, tool: str) -> tuple:
        return tuple(m.name for m in self.models(tool))

    def info(self, tool: str, name: str) -> Optional[ModelInfo]:
        return next((m for m in self.models(tool) if m.name == name), None)

    def efforts(self, tool: str, name: str = "") -> tuple:
        got = self.info(tool, name) if name else None
        if got is not None:
            return got.efforts
        if tool == "opencode":
            return ()
        return CLAUDE_EFFORTS if tool == "claude" else DEFAULT_EFFORTS

    def has(self, tool: str, name: str) -> bool:
        return name in self.names(tool)

    def native(self, tool: str) -> Choice:
        """工具自己的配置里写的模型 / effort（飞书没指定时实际用的就是它）；读不到返回空。"""
        model = effort = ""
        try:
            if tool == "claude":
                with open(self._claude, encoding="utf-8") as handle:
                    data = json.load(handle)
                model = data.get("model", "") if isinstance(data, dict) else ""
            elif tool == "codex":
                with open(os.path.join(self._codex_home, "config.toml"), encoding="utf-8") as handle:
                    for line in handle:
                        hit = re.match(r'^\s*(model|model_reasoning_effort)\s*=\s*"([^"]+)"', line)
                        if hit and hit.group(1) == "model" and not model:
                            model = hit.group(2)
                        elif hit and hit.group(1) == "model_reasoning_effort" and not effort:
                            effort = hit.group(2)
                        elif re.match(r"^\s*\[", line):
                            break
            elif tool == "opencode":
                from .opencode import default_model

                model = default_model()
        except (OSError, ValueError, ImportError):
            return Choice()
        model = model if safe_name(model) else ""
        effort = effort if effort and _EFFORT_RE.match(effort) else ""
        return Choice(model, effort)

    def _read(self, tool: str) -> tuple:
        if tool == "claude":
            return self._read_claude()
        if tool == "codex":
            return self._read_codex()
        if tool == "opencode":
            return self._read_opencode()
        return ()

    def _read_opencode(self) -> tuple:
        """opencode 的模型：`~/.config/opencode/opencode.json` 的 provider.*.models（provider/model 全名）。

        默认用的那个（`fleet/opencode.default_model()`：主人 opencode 配置里的 model）排第一；opencode 没有 effort。
        """
        path = os.path.expanduser("~/.config/opencode/opencode.json")
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        names: list = []
        for provider, body in ((data.get("provider") or {}) if isinstance(data, dict) else {}).items():
            for model in ((body or {}).get("models") or {}) if isinstance(body, dict) else {}:
                full = f"{provider}/{model}"
                if safe_name(full):
                    names.append(full)
        try:
            from .opencode import default_model

            DEFAULT_MODEL = default_model()
        except Exception:  # noqa: BLE001
            DEFAULT_MODEL = ""
        if DEFAULT_MODEL in names:
            names.remove(DEFAULT_MODEL)
        if DEFAULT_MODEL and safe_name(DEFAULT_MODEL):
            names.insert(0, DEFAULT_MODEL)
        return tuple(ModelInfo(n, ()) for n in names[:MAX_LIST])

    def _read_claude(self) -> tuple:
        with open(self._claude, encoding="utf-8") as handle:
            data = json.load(handle)
        opts = ((data.get("modelPicker") or {}).get("options") or []) if isinstance(data, dict) else []
        native, routed = [], []
        for opt in opts:
            name = opt.get("model") if isinstance(opt, dict) else None
            if not safe_name(name):
                continue
            (routed if opt.get("behavesAs") else native).append(name)
        names = list(dict.fromkeys(native + routed))
        current = data.get("model") if isinstance(data, dict) else None
        if safe_name(current) and current not in names:
            names.insert(0, current)
        return tuple(ModelInfo(n, CLAUDE_EFFORTS) for n in names)

    def _read_codex(self, visible_only: bool = True) -> tuple:
        path = ""
        cfg = os.path.join(self._codex_home, "config.toml")
        try:
            with open(cfg, encoding="utf-8") as handle:
                for line in handle:
                    match = re.match(r'^\s*model_catalog_json\s*=\s*"([^"]+)"', line)
                    if match:
                        path = match.group(1)
                        break
        except OSError:
            return ()
        if not path:
            return ()
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            path = os.path.join(self._codex_home, path)
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        rows = data.get("models") if isinstance(data, dict) else data
        out = []
        for row in sorted((r for r in rows or [] if isinstance(r, dict)), key=lambda r: r.get("priority") or 999):
            name = row.get("slug")
            if not safe_name(name) or (visible_only and row.get("visibility") != "list"):
                continue
            levels = []
            for level in row.get("supported_reasoning_levels") or []:
                effort = level.get("effort") if isinstance(level, dict) else level
                if isinstance(effort, str) and _EFFORT_RE.match(effort):
                    levels.append(effort)
            default = row.get("default_reasoning_level") or ""
            out.append(ModelInfo(name, tuple(levels) or DEFAULT_EFFORTS,
                                 default if isinstance(default, str) else ""))
        return tuple(out)


@dataclass(frozen=True)
class Choice:
    model: str = ""
    effort: str = ""

    def text(self) -> str:
        if not self.model and not self.effort:
            return "工具默认"
        effort = f" / {EFFORT_LABELS.get(self.effort, self.effort)}" if self.effort else ""
        return f"{self.model or '工具默认'}{effort}"


class ModelPrefs:
    """落盘的默认模型（按工具）和会话级覆盖（按 tool:sid）。"""

    MAX_SESSIONS = 300

    def __init__(self, path: str, catalog: Catalog) -> None:
        self._path = path
        self.catalog = catalog
        self._lock = threading.Lock()
        self._defaults: dict = {}
        self._sessions: dict = {}
        self.last_save_ok = True
        self._load()

    def _load(self) -> None:
        try:
            with open(self._path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for tool, row in (data.get("defaults") or {}).items():
            got = self._clean(tool, row)
            if got is not None:
                self._defaults[tool] = got
        for key, row in (data.get("sessions") or {}).items():
            tool = str(key).split(":", 1)[0]
            got = self._clean(tool, row)
            if got is not None:
                self._sessions[str(key)] = got

    @staticmethod
    def _clean(tool: str, row: object) -> Optional[Choice]:
        if tool not in TOOLS or not isinstance(row, dict):
            return None
        model = row.get("model") or ""
        effort = row.get("effort") or ""
        if model and not safe_name(model):
            return None
        if effort and not (isinstance(effort, str) and _EFFORT_RE.match(effort)):
            effort = ""
        return Choice(model, effort)

    def _save(self) -> bool:
        payload = {
            "defaults": {t: {"model": c.model, "effort": c.effort} for t, c in self._defaults.items()},
            "sessions": {k: {"model": c.model, "effort": c.effort} for k, c in self._sessions.items()},
        }
        try:
            directory = os.path.dirname(self._path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory or None, delete=False) as tmp:
                json.dump(payload, tmp, ensure_ascii=False)
                tmp_path = tmp.name
            os.replace(tmp_path, self._path)
            self.last_save_ok = True
        except OSError:
            logger.exception("模型设置落盘失败")
            self.last_save_ok = False
        return self.last_save_ok

    def _valid(self, tool: str, model: str, effort: str) -> bool:
        if tool not in TOOLS:
            return False
        if model and not self.catalog.has(tool, model):
            return False
        if effort and effort not in self.catalog.efforts(tool, model):
            return False
        return True

    def default(self, tool: str) -> Choice:
        with self._lock:
            return self._defaults.get(tool, Choice())

    def set_default(self, tool: str, model: Optional[str] = None, effort: Optional[str] = None) -> bool:
        with self._lock:
            old = self._defaults.get(tool, Choice())
            new = Choice(old.model if model is None else model, old.effort if effort is None else effort)
            if model is not None and effort is None and new.effort not in self.catalog.efforts(tool, new.model):
                new = Choice(new.model, "")
            if not self._valid(tool, new.model, new.effort):
                return False
            self._defaults[tool] = new
            return self._save()

    def session(self, tool: str, sid: str) -> Choice:
        with self._lock:
            return self._sessions.get(f"{tool}:{sid}", Choice())

    def set_session(self, tool: str, sid: str, model: Optional[str] = None, effort: Optional[str] = None) -> bool:
        if not sid:
            return False
        key = f"{tool}:{sid}"
        with self._lock:
            old = self._sessions.get(key, Choice())
            new = Choice(old.model if model is None else model, old.effort if effort is None else effort)
            if model is not None and effort is None and new.effort not in self.catalog.efforts(tool, new.model):
                new = Choice(new.model, "")
            if not self._valid(tool, new.model, new.effort):
                return False
            self._sessions.pop(key, None)
            self._sessions[key] = new
            while len(self._sessions) > self.MAX_SESSIONS:
                self._sessions.pop(next(iter(self._sessions)))
            return self._save()

    def effective(self, tool: str, sid: str = "") -> Choice:
        """这一轮实际用什么：会话覆盖 > 工具默认 > 工具自己的配置（空串）。"""
        base = self.default(tool)
        own = self.session(tool, sid) if sid else Choice()
        model = own.model or base.model
        effort = own.effort or (base.effort if not own.model or own.model == base.model else "")
        if effort and effort not in self.catalog.efforts(tool, model):
            effort = ""
        return Choice(model, effort)
