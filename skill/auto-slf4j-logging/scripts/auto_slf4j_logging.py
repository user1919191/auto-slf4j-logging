#!/usr/bin/env python3
"""V2: Auto insert SLF4J logs into Java classes using profile-driven rules.

Key upgrades:
- Resolve class by class name (search ClassName.java under project root)
- Batch processing for multiple class names/files
- AST-first insertion with javalang (fallback to heuristic mode)
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    import javalang  # type: ignore
except Exception:
    javalang = None


DEFAULT_EXTERNAL_PATTERNS = [
    r"\bRestTemplate\b",
    r"\bWebClient\b",
    r"\bFeign\b",
    r"\bFeignClient\b",
    r"\bOkHttp\b",
    r"\bHttpClient\b",
    r"\bJedis\b",
    r"\bRedisTemplate\b",
    r"\bKafkaTemplate\b",
    r"\bRabbitTemplate\b",
    r"\.postJson\(",
    r"\.send\(",
    r"\.execute\(",
    r"\.exchange\(",
    r"\.query\(",
]

SENSITIVE_FIELD_PATTERNS = [
    re.compile(r"password", re.IGNORECASE),
    re.compile(r"token", re.IGNORECASE),
    re.compile(r"secret", re.IGNORECASE),
    re.compile(r"idCard", re.IGNORECASE),
    re.compile(r"phone", re.IGNORECASE),
]

KEY_ID_PARAM_PATTERNS = [
    re.compile(r".*id$", re.IGNORECASE),
    re.compile(r".*code$", re.IGNORECASE),
    re.compile(r".*no$", re.IGNORECASE),
    re.compile(r".*key$", re.IGNORECASE),
    re.compile(r".*status$", re.IGNORECASE),
    re.compile(r".*type$", re.IGNORECASE),
    re.compile(r".*biz.*", re.IGNORECASE),
]

HTTP_METHOD_MAP = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "DeleteMapping": "DELETE",
    "PatchMapping": "PATCH",
}

ACTION_PREFIXES = {
    "create": "create",
    "save": "create",
    "add": "create",
    "submit": "submit",
    "register": "register",
    "import": "import",
    "approve": "approve",
    "reject": "reject",
    "update": "update",
    "edit": "update",
    "modify": "update",
    "delete": "delete",
    "remove": "delete",
    "cancel": "cancel",
    "close": "close",
    "get": "query",
    "query": "query",
    "find": "query",
    "search": "query",
    "list": "query",
    "page": "query",
    "detail": "query",
    "load": "query",
    "sync": "sync",
    "push": "push",
    "pull": "pull",
    "fetch": "fetch",
    "notify": "notify",
    "send": "send",
    "publish": "publish",
    "process": "process",
    "handle": "process",
    "execute": "execute",
    "run": "run",
    "consume": "consume",
    "listen": "consume",
    "retry": "retry",
    "pay": "payment",
    "refund": "refund",
    "settle": "settle",
    "dispatch": "dispatch",
}


@dataclass
class InsertAction:
    line_index: int
    content: str
    reason: str


@dataclass
class MethodRange:
    name: str
    params: List[str]
    start_line: int  # 1-based
    end_line: int    # 1-based


def load_profile(profile_path: Path) -> Dict:
    if not profile_path.exists():
        raise FileNotFoundError(f"Profile not found: {profile_path}")

    suffix = profile_path.suffix.lower()
    raw = profile_path.read_text(encoding="utf-8-sig")

    if suffix == ".json":
        return json.loads(raw)

    if suffix in {".yml", ".yaml"}:
        try:
            import yaml  # type: ignore
        except ImportError as exc:
            raise RuntimeError("YAML profile requires PyYAML. Install `pip install pyyaml`.") from exc
        return yaml.safe_load(raw)

    raise ValueError("Unsupported profile format, use .json/.yml/.yaml")


def read_lines(path: Path) -> List[str]:
    return path.read_text(encoding="utf-8-sig").splitlines(keepends=True)


def write_lines(path: Path, lines: Sequence[str]) -> None:
    path.write_text("".join(lines), encoding="utf-8")


def detect_indent(line: str) -> str:
    m = re.match(r"\s*", line)
    return m.group(0) if m else ""


def has_logger(lines: Sequence[str]) -> bool:
    content = "".join(lines)
    return "@Slf4j" in content or bool(re.search(r"\bLogger\s+\w+\s*=\s*LoggerFactory\.getLogger\(", content))


def class_declaration_index(lines: Sequence[str]) -> Optional[int]:
    for i, line in enumerate(lines):
        if re.search(r"\bclass\b", line) and "{" in line:
            return i
    return None


def current_class_name(lines: Sequence[str]) -> str:
    idx = class_declaration_index(lines)
    if idx is None:
        return "UnknownClass"
    match = re.search(r"\bclass\s+(\w+)", lines[idx])
    return match.group(1) if match else "UnknownClass"


def collect_annotation_block(lines: Sequence[str], start_line: int, limit: int = 8) -> List[str]:
    annotations: List[str] = []
    idx = start_line - 2
    steps = 0
    while idx >= 0 and steps < limit:
        current = lines[idx].strip()
        steps += 1
        if not current:
            break
        if current.startswith("@"):
            annotations.append(current)
            idx -= 1
            continue
        if current.startswith("//") or current.startswith("/*") or current.startswith("*"):
            idx -= 1
            continue
        break
    annotations.reverse()
    return annotations


def extract_path_from_annotation(annotation_line: str) -> Optional[str]:
    match = re.search(r'@[\w.]+\((?:value\s*=\s*)?"([^"]+)"', annotation_line)
    if match:
        return match.group(1)
    match = re.search(r'path\s*=\s*"([^"]+)"', annotation_line)
    if match:
        return match.group(1)
    return None


def parse_mapping_annotation(annotation_line: str) -> Tuple[Optional[str], Optional[str]]:
    for annotation_name, http_method in HTTP_METHOD_MAP.items():
        if annotation_line.startswith(f"@{annotation_name}"):
            return http_method, extract_path_from_annotation(annotation_line)
    if annotation_line.startswith("@RequestMapping"):
        path = extract_path_from_annotation(annotation_line)
        method_match = re.search(r"RequestMethod\.([A-Z]+)", annotation_line)
        return (method_match.group(1) if method_match else None), path
    return None, None


def normalize_path(base_path: Optional[str], sub_path: Optional[str]) -> Optional[str]:
    if not base_path and not sub_path:
        return None
    if not base_path:
        return sub_path
    if not sub_path:
        return base_path
    return f"{base_path.rstrip('/')}/{sub_path.lstrip('/')}"


def infer_class_context(lines: Sequence[str]) -> Dict[str, object]:
    class_name = current_class_name(lines)
    class_idx = class_declaration_index(lines)
    annotations = collect_annotation_block(lines, class_idx + 1) if class_idx is not None else []
    lower_name = class_name.lower()
    joined = " ".join(annotations)
    role = "other"
    base_path = None

    for annotation in annotations:
        if annotation.startswith("@RequestMapping"):
            _, base_path = parse_mapping_annotation(annotation)

    if "@RestController" in joined or "@Controller" in joined or lower_name.endswith("controller"):
        role = "controller"
    elif "@Service" in joined or lower_name.endswith("service"):
        role = "service"
    elif "@FeignClient" in joined or lower_name.endswith("client") or lower_name.endswith("gateway"):
        role = "client"
    elif "@KafkaListener" in joined or "@RabbitListener" in joined or lower_name.endswith("listener") or lower_name.endswith("consumer"):
        role = "listener"
    elif "@Scheduled" in joined or lower_name.endswith("job") or lower_name.endswith("task"):
        role = "job"
    elif "@Repository" in joined or "@Mapper" in joined or lower_name.endswith("repository") or lower_name.endswith("dao") or lower_name.endswith("mapper"):
        role = "repository"
    elif re.search(r"(dto|vo|po|do|entity|request|response|query|command|bo)$", lower_name):
        role = "model"

    return {
        "name": class_name,
        "role": role,
        "annotations": annotations,
        "base_path": base_path,
        "skip_default_logging": role in {"model", "repository"},
    }


def should_include_trace_arg(profile: Dict) -> bool:
    fmt = profile.get("format", {})
    return bool(fmt.get("include_trace_id", False) and fmt.get("trace_source", "layout") == "mdc_get")


def ensure_logger(lines: List[str], require_mdc_import: bool = False) -> Tuple[List[str], List[str]]:
    hits: List[str] = []
    out = copy.deepcopy(lines)
    content = "".join(out)

    if require_mdc_import and "import org.slf4j.MDC;" not in content:
        import_idx = max((i for i, ln in enumerate(out) if ln.startswith("import ")), default=-1)
        out.insert(import_idx + 1 if import_idx >= 0 else 0, "import org.slf4j.MDC;\n")
        hits.append("import.mdc-added")
        content = "".join(out)

    if has_logger(out):
        return out, hits

    if "import lombok" in content or "@Data" in content or "@Builder" in content:
        if "import lombok.extern.slf4j.Slf4j;" not in content:
            import_idx = max((i for i, ln in enumerate(out) if ln.startswith("import ")), default=-1)
            out.insert(import_idx + 1 if import_idx >= 0 else 0, "import lombok.extern.slf4j.Slf4j;\n")
        cidx = class_declaration_index(out)
        if cidx is not None and "@Slf4j" not in "".join(out[max(0, cidx - 3): cidx + 1]):
            out.insert(cidx, "@Slf4j\n")
        hits.append("logger.lombok-added")
        return out, hits

    if "import org.slf4j.Logger;" not in content:
        import_idx = max((i for i, ln in enumerate(out) if ln.startswith("import ")), default=-1)
        at = import_idx + 1 if import_idx >= 0 else 0
        out.insert(at, "import org.slf4j.Logger;\n")
        out.insert(at + 1, "import org.slf4j.LoggerFactory;\n")

    cidx = class_declaration_index(out)
    if cidx is not None:
        indent = detect_indent(out[cidx]) + "    "
        class_name = current_class_name(out)
        out.insert(cidx + 1, f"{indent}private static final Logger log = LoggerFactory.getLogger({class_name}.class);\n")
        hits.append("logger.field-added")

    return out, hits


def parse_param_names_from_signature(sig: str) -> List[str]:
    names: List[str] = []
    for p in sig.split(","):
        p = p.strip()
        if not p:
            continue
        p = re.sub(r"@\w+(\([^)]*\))?\s*", "", p)
        tokens = p.split()
        if not tokens:
            continue
        name = tokens[-1].replace("...", "")
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*", name):
            names.append(name)
    return names


def find_method_end(lines: Sequence[str], start_idx_zero: int) -> Optional[int]:
    depth = 0
    seen = False
    for i in range(start_idx_zero, len(lines)):
        line = lines[i]
        opens = line.count("{")
        closes = line.count("}")
        if opens > 0:
            seen = True
        depth += opens
        depth -= closes
        if seen and depth == 0:
            return i + 1
    return None


def parse_methods_heuristic(lines: Sequence[str]) -> List[MethodRange]:
    methods: List[MethodRange] = []
    pattern = re.compile(
        r"(?:public|private|protected)?\s*(?:static\s+)?(?:final\s+)?"
        r"(?:[\w<>\[\],?\s]+)\s+(\w+)\s*\(([^)]*)\)\s*(?:throws\s+[^{]+)?\{"
    )
    for i, line in enumerate(lines):
        txt = line.strip()
        if not txt.endswith("{"):
            continue
        if any(txt.startswith(x) for x in ("if ", "if(", "for ", "for(", "while ", "while(", "switch ", "switch(")):
            continue
        if " class " in txt or txt.startswith("class "):
            continue
        m = pattern.search(txt)
        if not m:
            continue
        name = m.group(1)
        params = parse_param_names_from_signature(m.group(2).strip())
        end = find_method_end(lines, i)
        if end and end > i + 1:
            methods.append(MethodRange(name=name, params=params, start_line=i + 1, end_line=end))
    return methods


def parse_methods_ast(source_code: str, lines: Sequence[str]) -> Tuple[List[MethodRange], Dict[str, List[int]]]:
    if javalang is None:
        raise RuntimeError("javalang not installed")

    tree = javalang.parse.parse(source_code)
    methods: List[MethodRange] = []
    marks: Dict[str, List[int]] = {
        "returns": [],
        "throws": [],
        "loops": [],
        "catches": [],
        "external_calls": [],
    }

    for _, node in tree.filter(javalang.tree.MethodDeclaration):
        if not node.position:
            continue
        start = node.position.line
        end = find_method_end(lines, start - 1) or start
        params = [p.name for p in (node.parameters or []) if getattr(p, "name", None)]
        methods.append(MethodRange(name=node.name, params=params, start_line=start, end_line=end))

    for _, node in tree.filter(javalang.tree.ConstructorDeclaration):
        if not node.position:
            continue
        start = node.position.line
        end = find_method_end(lines, start - 1) or start
        params = [p.name for p in (node.parameters or []) if getattr(p, "name", None)]
        methods.append(MethodRange(name=node.name, params=params, start_line=start, end_line=end))

    for _, node in tree.filter(javalang.tree.ReturnStatement):
        if node.position:
            marks["returns"].append(node.position.line)

    for _, node in tree.filter(javalang.tree.ThrowStatement):
        if node.position:
            marks["throws"].append(node.position.line)

    for _, node in tree.filter(javalang.tree.CatchClause):
        pos = None
        if getattr(node, "parameter", None) and getattr(node.parameter, "position", None):
            pos = node.parameter.position.line
        elif getattr(node, "block", None) and getattr(node.block, "position", None):
            pos = node.block.position.line
        if pos:
            marks["catches"].append(pos)

    loop_types = (
        javalang.tree.ForStatement,
        javalang.tree.WhileStatement,
        javalang.tree.DoStatement,
        javalang.tree.EnhancedForControl,
    )
    for _, node in tree.filter(loop_types):
        if getattr(node, "position", None):
            marks["loops"].append(node.position.line)

    for _, node in tree.filter(javalang.tree.MethodInvocation):
        if not node.position:
            continue
        text = f"{getattr(node, 'qualifier', '')}.{node.member}("
        if any(re.search(p, text) for p in DEFAULT_EXTERNAL_PATTERNS):
            marks["external_calls"].append(node.position.line)

    methods.sort(key=lambda m: (m.start_line, m.end_line))
    for k in marks:
        marks[k] = sorted(set(marks[k]))
    return methods, marks


def safe_expr(param_name: str) -> str:
    for p in SENSITIVE_FIELD_PATTERNS:
        if p.search(param_name):
            return '"***"'
    return param_name


def prioritize_params(param_names: Sequence[str], max_preview: int) -> List[str]:
    ranked = sorted(
        list(param_names),
        key=lambda value: (
            0 if any(pattern.match(value) for pattern in KEY_ID_PARAM_PATTERNS) else 1,
            len(value),
            value,
        ),
    )
    return ranked[:max_preview]


def infer_action(method_name: str, annotations: Sequence[str], keywords: Sequence[str], class_role: str) -> str:
    lower_name = method_name.lower()
    for prefix, action in ACTION_PREFIXES.items():
        if lower_name.startswith(prefix):
            return action
    for keyword in keywords:
        if keyword and keyword.lower() in lower_name:
            return keyword.lower()
    joined = " ".join(annotations)
    if "@Scheduled" in joined or class_role == "job":
        return "schedule"
    if "@KafkaListener" in joined or "@RabbitListener" in joined or class_role == "listener":
        return "consume"
    if class_role == "controller":
        return "api"
    if class_role == "client":
        return "call_remote"
    return "process"


def build_method_contexts(
    lines: Sequence[str],
    methods: Sequence[MethodRange],
    class_context: Dict[str, object],
    keywords: Sequence[str],
    profile: Dict,
) -> Dict[str, Dict[str, object]]:
    contexts: Dict[str, Dict[str, object]] = {}
    min_business_lines = int(profile.get("business", {}).get("min_business_method_lines", 5))
    for method in methods:
        annotations = collect_annotation_block(lines, method.start_line)
        http_method = None
        endpoint = None
        for annotation in annotations:
            parsed_method, parsed_path = parse_mapping_annotation(annotation)
            if parsed_method:
                http_method = parsed_method
            if parsed_path:
                endpoint = normalize_path(class_context.get("base_path"), parsed_path)
        if class_context.get("role") == "controller" and endpoint is None:
            endpoint = class_context.get("base_path")

        business_length = method.end_line - method.start_line
        lower_name = method.name.lower()
        trivial_name = (
            (lower_name.startswith("get") and not method.params and business_length <= 3)
            or (lower_name.startswith("is") and not method.params and business_length <= 3)
            or (lower_name.startswith("set") and len(method.params) == 1 and business_length <= 3)
            or lower_name in {"hashcode", "equals", "tostring"}
        )
        criticality = "high" if (
            any(name in lower_name for name in ("pay", "refund", "approve", "reject", "cancel"))
            or any(tag in " ".join(annotations) for tag in ("@Transactional", "@Retryable", "@Scheduled", "@KafkaListener", "@RabbitListener"))
        ) else "normal"
        entry_exit_enabled = (not trivial_name and business_length >= min_business_lines)
        if lower_name == "main":
            entry_exit_enabled = False
        if class_context.get("role") == "controller":
            entry_exit_enabled = True
        if class_context.get("skip_default_logging") and criticality != "high":
            entry_exit_enabled = False

        contexts[f"{method.name}@{method.start_line}"] = {
            "annotations": annotations,
            "http_method": http_method,
            "endpoint": endpoint,
            "action": infer_action(method.name, annotations, keywords, str(class_context.get("role", "other"))),
            "criticality": criticality,
            "entry_exit_enabled": entry_exit_enabled,
            "allow_keyword": lower_name != "main" and not trivial_name,
        }
    return contexts


def build_static_fields(
    event: str,
    class_context: Dict[str, object],
    method: MethodRange,
    method_context: Dict[str, object],
    line_no: int,
    profile: Dict,
) -> List[Tuple[str, str]]:
    fmt = profile.get("format", {})
    fields: List[Tuple[str, str]] = [("event", event)]
    if fmt.get("include_role", True):
        fields.append(("role", str(class_context.get("role", "other"))))
    if fmt.get("include_class", True):
        fields.append(("class", str(class_context.get("name", "UnknownClass"))))
    if fmt.get("include_method", True):
        fields.append(("method", method.name))
    if fmt.get("include_line", True):
        fields.append(("line", str(line_no)))
    if fmt.get("include_action", True):
        fields.append(("action", str(method_context.get("action", "process"))))
    if fmt.get("include_http_method", True) and method_context.get("http_method"):
        fields.append(("http", str(method_context["http_method"])))
    if fmt.get("include_endpoint", True) and method_context.get("endpoint"):
        fields.append(("endpoint", str(method_context["endpoint"])))
    return fields


def format_log_statement(
    level: str,
    indent: str,
    event: str,
    class_context: Dict[str, object],
    method: MethodRange,
    method_context: Dict[str, object],
    line_no: int,
    profile: Dict,
    param_names: Optional[Sequence[str]] = None,
    static_pairs: Optional[Sequence[Tuple[str, str]]] = None,
    extra_pairs: Optional[Sequence[Tuple[str, str]]] = None,
) -> str:
    fields = build_static_fields(event, class_context, method, method_context, line_no, profile)
    message_parts = [f"{key}={value}" for key, value in fields]
    args: List[str] = []

    for key, value in static_pairs or []:
        message_parts.append(f"{key}={value}")

    if should_include_trace_arg(profile):
        trace_key = profile.get("format", {}).get("trace_key", "traceId")
        message_parts.append("traceId={}")
        args.append(f'MDC.get("{trace_key}")')

    for name in param_names or []:
        message_parts.append(f"{name}={{}}")
        args.append(safe_expr(name))

    for key, value in extra_pairs or []:
        message_parts.append(f"{key}={{}}")
        args.append(value)

    message = " ".join(message_parts)
    if args:
        return f'{indent}log.{level}("{message}", {", ".join(args)});\n'
    return f'{indent}log.{level}("{message}");\n'


def build_loop(level: str, indent: str, every_n: int, class_context: Dict[str, object], method: MethodRange, method_context: Dict[str, object], line_no: int, profile: Dict) -> str:
    inner = format_log_statement(
        level=level,
        indent="",
        event="loop_progress",
        class_context=class_context,
        method=method,
        method_context=method_context,
        line_no=line_no,
        profile=profile,
        extra_pairs=[("every", str(every_n))],
    ).strip()
    return f"{indent}if (log.isDebugEnabled()) {{ {inner} }}\n"


def in_method(line_no: int, methods: Sequence[MethodRange]) -> Optional[MethodRange]:
    for m in methods:
        if m.start_line < line_no < m.end_line:
            return m
    return None


def contains_keywords(line: str, keywords: Sequence[str]) -> Optional[str]:
    lowered = line.lower()
    for kw in keywords:
        if kw.lower() in lowered:
            return kw
    return None


def should_skip(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if s.startswith("//") or s.startswith("/*") or s.startswith("*"):
        return True
    if "log." in s:
        return True
    return False


def dedupe_actions(actions: Sequence[InsertAction]) -> List[InsertAction]:
    seen: Set[Tuple[int, str]] = set()
    out: List[InsertAction] = []
    for a in sorted(actions, key=lambda x: x.line_index):
        key = (a.line_index, a.content)
        if key in seen:
            continue
        seen.add(key)
        out.append(a)
    return out


def apply_actions(lines: Sequence[str], actions: Sequence[InsertAction]) -> List[str]:
    out = list(lines)
    offset = 0
    for a in sorted(actions, key=lambda x: x.line_index):
        idx = a.line_index + offset
        if idx < 0:
            idx = 0
        if idx > len(out):
            idx = len(out)
        out.insert(idx, a.content)
        offset += 1
    return out


def generate_actions(
    lines: List[str],
    keywords: Sequence[str],
    profile: Dict,
    source_code: str,
) -> Tuple[List[InsertAction], List[str], str, Dict[str, object], Dict[str, Dict[str, object]], List[MethodRange]]:
    levels = profile.get("levels", {})
    freq = profile.get("frequency", {})
    dv = profile.get("data_volume", {})
    perf = profile.get("performance", {})

    method_entry_level = levels.get("method_entry", "debug")
    method_exit_level = levels.get("method_exit", "debug")
    keyword_level = levels.get("biz_success", "info")
    recoverable_level = levels.get("recoverable_exception", "warn")
    fatal_level = levels.get("unrecoverable_exception", "error")

    loop_every_n = int(freq.get("loop_log_every_n", 100))
    max_preview = int(dv.get("max_collection_preview", 5))
    require_guard = bool(perf.get("require_guard_for_debug_heavy", True))
    max_keyword_per_method = int(profile.get("max_keyword_logs_per_method", 2))
    allow_keyword_on_model = bool(profile.get("business", {}).get("allow_keyword_log_on_model", False))

    actions: List[InsertAction] = []
    hits: List[str] = []

    mode = "heuristic"
    marks = {"returns": [], "throws": [], "loops": [], "catches": [], "external_calls": []}
    methods = parse_methods_heuristic(lines)
    class_context = infer_class_context(lines)

    if javalang is not None:
        try:
            methods, marks = parse_methods_ast(source_code, lines)
            mode = "ast"
        except Exception:
            mode = "heuristic"

    method_contexts = build_method_contexts(lines, methods, class_context, keywords, profile)

    for m in methods:
        context_key = f"{m.name}@{m.start_line}"
        method_context = method_contexts[context_key]
        if not method_context.get("entry_exit_enabled"):
            continue
        signature_line = lines[m.start_line - 1]
        indent = detect_indent(signature_line) + "    "
        picked_params = prioritize_params(m.params, max_preview)
        actions.append(
            InsertAction(
                m.start_line,
                format_log_statement(
                    level=method_entry_level,
                    indent=indent,
                    event="method_entry",
                    class_context=class_context,
                    method=m,
                    method_context=method_context,
                    line_no=m.start_line,
                    profile=profile,
                    param_names=picked_params,
                ),
                "method.entry",
            )
        )
        hits.append("rule.method-entry")

    return_lines = marks["returns"] if mode == "ast" else []
    if not return_lines:
        return_lines = [i + 1 for i, line in enumerate(lines) if re.search(r"\breturn\b", line)]
    for ln in return_lines:
        m = in_method(ln, methods)
        if not m:
            continue
        method_context = method_contexts[f"{m.name}@{m.start_line}"]
        if not method_context.get("entry_exit_enabled"):
            continue
        indent = detect_indent(lines[ln - 1])
        actions.append(
            InsertAction(
                ln - 1,
                format_log_statement(
                    level=method_exit_level,
                    indent=indent,
                    event="method_exit",
                    class_context=class_context,
                    method=m,
                    method_context=method_context,
                    line_no=ln,
                    profile=profile,
                ),
                "method.exit",
            )
        )
        hits.append("rule.method-exit")

    throw_lines = marks["throws"] if mode == "ast" else []
    if not throw_lines:
        throw_lines = [i + 1 for i, line in enumerate(lines) if "throw new " in line]
    for ln in throw_lines:
        m = in_method(ln, methods)
        if not m:
            continue
        method_context = method_contexts[f"{m.name}@{m.start_line}"]
        indent = detect_indent(lines[ln - 1])
        actions.append(
            InsertAction(
                ln - 1,
                format_log_statement(
                    level=recoverable_level,
                    indent=indent,
                    event="throw_exception",
                    class_context=class_context,
                    method=m,
                    method_context=method_context,
                    line_no=ln,
                    profile=profile,
                ),
                "throw.line",
            )
        )
        hits.append("rule.throw-warn")

    catch_lines = marks["catches"] if mode == "ast" else []
    if not catch_lines:
        catch_lines = [i + 1 for i, line in enumerate(lines) if "catch (" in line]
    for ln in catch_lines:
        m = in_method(ln, methods)
        if not m:
            continue
        method_context = method_contexts[f"{m.name}@{m.start_line}"]
        indent = detect_indent(lines[ln - 1]) + "    "
        actions.append(
            InsertAction(
                ln,
                format_log_statement(
                    level=fatal_level,
                    indent=indent,
                    event="exception_caught",
                    class_context=class_context,
                    method=m,
                    method_context=method_context,
                    line_no=ln,
                    profile=profile,
                ),
                "catch.block",
            )
        )
        hits.append("rule.catch-error")

    loop_lines = marks["loops"] if mode == "ast" else []
    if not loop_lines:
        loop_lines = [i + 1 for i, line in enumerate(lines) if re.search(r"\b(for|while)\s*\(", line)]
    loop_level = "debug" if require_guard else "info"
    for ln in loop_lines:
        m = in_method(ln, methods)
        if not m:
            continue
        method_context = method_contexts[f"{m.name}@{m.start_line}"]
        if class_context.get("role") == "model":
            continue
        indent = detect_indent(lines[ln - 1]) + "    "
        actions.append(
            InsertAction(
                ln,
                build_loop(loop_level, indent, loop_every_n, class_context, m, method_context, ln, profile),
                "loop.guard",
            )
        )
        hits.append("rule.loop-guard")

    external_lines = marks["external_calls"] if mode == "ast" else []
    if not external_lines:
        patterns = [re.compile(p) for p in profile.get("external_call_patterns", DEFAULT_EXTERNAL_PATTERNS)]
        external_lines = [
            i + 1 for i, line in enumerate(lines) if any(p.search(line) for p in patterns)
        ]
    for ln in external_lines:
        m = in_method(ln, methods)
        if not m:
            continue
        method_context = method_contexts[f"{m.name}@{m.start_line}"]
        indent = detect_indent(lines[ln - 1])
        actions.append(
            InsertAction(
                ln - 1,
                format_log_statement(
                    level="info",
                    indent=indent,
                    event="external_call",
                    class_context=class_context,
                    method=m,
                    method_context=method_context,
                    line_no=ln,
                    profile=profile,
                ),
                "external.call",
            )
        )
        hits.append("rule.external-call")

    kw_counter: Dict[str, int] = {}
    for i, line in enumerate(lines, start=1):
        if should_skip(line):
            continue
        m = in_method(i, methods)
        if not m:
            continue
        if class_context.get("role") == "model" and not allow_keyword_on_model:
            continue
        kw = contains_keywords(line, keywords)
        if not kw:
            continue
        key = f"{m.name}@{m.start_line}"
        method_context = method_contexts[key]
        if not method_context.get("allow_keyword", True):
            continue
        current = kw_counter.get(key, 0)
        if current >= max_keyword_per_method:
            continue
        kw_counter[key] = current + 1
        indent = detect_indent(line)
        actions.append(
            InsertAction(
                i - 1,
                format_log_statement(
                    level=keyword_level,
                    indent=indent,
                    event="keyword_hit",
                    class_context=class_context,
                    method=m,
                    method_context=method_context,
                    line_no=i,
                    profile=profile,
                    static_pairs=[("keyword", kw)],
                ),
                "keyword.hit",
            )
        )
        hits.append("rule.keyword")

    return dedupe_actions(actions), sorted(set(hits)), mode, class_context, method_contexts, methods


def unified_diff(old: Sequence[str], new: Sequence[str], path: str) -> str:
    return "".join(
        difflib.unified_diff(old, new, fromfile=f"a/{path}", tofile=f"b/{path}", lineterm="")
    )


def parse_csv_arg(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [x.strip() for x in value.split(",") if x.strip()]


def summarize_methods(methods: Sequence[MethodRange], method_contexts: Dict[str, Dict[str, object]]) -> List[Dict[str, object]]:
    summary: List[Dict[str, object]] = []
    for method in methods:
        context = method_contexts.get(f"{method.name}@{method.start_line}", {})
        summary.append(
            {
                "name": method.name,
                "start_line": method.start_line,
                "end_line": method.end_line,
                "action": context.get("action"),
                "criticality": context.get("criticality"),
                "entry_exit_enabled": context.get("entry_exit_enabled"),
                "http_method": context.get("http_method"),
                "endpoint": context.get("endpoint"),
            }
        )
    return summary


def find_java_matches(project_root: Path, filename: str) -> List[Path]:
    matches: List[Path] = []
    rg_ok = False
    try:
        subprocess.run(["rg", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        rg_ok = True
    except Exception:
        rg_ok = False

    if rg_ok:
        proc = subprocess.run(["rg", "--files", str(project_root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
        for line in proc.stdout.splitlines():
            candidate = Path(line.strip())
            if candidate.name == filename:
                matches.append(candidate.resolve())
    else:
        matches = [path.resolve() for path in project_root.rglob("*.java") if path.name == filename]

    uniq: List[Path] = []
    seen: Set[str] = set()
    for match in sorted(matches):
        key = str(match)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(match)
    return uniq


def prompt_for_match(class_name: str, matches: Sequence[Path]) -> List[Path]:
    if not sys.stdin.isatty():
        raise RuntimeError(f"{class_name} has multiple matches and interactive prompt is unavailable")

    print(f"[CONFLICT] class `{class_name}` matched multiple files:", file=sys.stderr)
    for idx, match in enumerate(matches, start=1):
        print(f"  {idx}. {match}", file=sys.stderr)
    print("Choose one index, `a` for all, `s` to skip, `q` to abort.", file=sys.stderr)

    while True:
        choice = input("> ").strip().lower()
        if choice == "a":
            return list(matches)
        if choice == "s":
            return []
        if choice == "q":
            raise RuntimeError(f"user aborted while choosing match for {class_name}")
        if choice.isdigit():
            selected = int(choice)
            if 1 <= selected <= len(matches):
                return [matches[selected - 1]]
        print("Invalid choice, try again.", file=sys.stderr)


def resolve_class_names(
    project_root: Path,
    class_names: Sequence[str],
    conflict_strategy: str,
) -> Tuple[List[Path], Dict[str, str], Dict[str, List[str]]]:
    errors: Dict[str, str] = {}
    conflicts: Dict[str, List[str]] = {}
    resolved: List[Path] = []

    for cls in class_names:
        matches = find_java_matches(project_root, f"{cls}.java")
        if not matches:
            errors[cls] = "not found"
            continue
        if len(matches) == 1:
            resolved.append(matches[0])
            continue

        conflicts[cls] = [str(match) for match in matches]
        if conflict_strategy == "first":
            resolved.append(matches[0])
        elif conflict_strategy == "all":
            resolved.extend(matches)
        elif conflict_strategy == "skip":
            errors[cls] = "multiple matches skipped"
        elif conflict_strategy == "fail":
            errors[cls] = f"multiple matches: {', '.join(str(item) for item in matches[:5])}"
        else:
            try:
                resolved.extend(prompt_for_match(cls, matches))
            except RuntimeError as exc:
                errors[cls] = str(exc)

    return resolved, errors, conflicts


def process_file(class_file: Path, keywords: Sequence[str], profile: Dict, mode: str) -> Dict:
    original = read_lines(class_file)
    original_source = "".join(original)
    initial_actions, initial_rule_hits, initial_parse_mode, class_context, method_contexts, methods = generate_actions(
        original,
        keywords,
        profile,
        original_source,
    )

    if not initial_actions:
        return {
            "class_file": str(class_file),
            "parse_mode": initial_parse_mode,
            "class_context": {
                "name": class_context.get("name"),
                "role": class_context.get("role"),
                "base_path": class_context.get("base_path"),
            },
            "method_summaries": summarize_methods(methods, method_contexts),
            "inserted_log_count": 0,
            "logger_changes": [],
            "rule_hits": initial_rule_hits,
            "insertions": [],
            "diff": "" if mode == "suggest" else None,
        }

    with_logger, logger_hits = ensure_logger(original, require_mdc_import=should_include_trace_arg(profile))
    source_code = "".join(with_logger)
    actions, rule_hits, parse_mode, class_context, method_contexts, methods = generate_actions(
        with_logger,
        keywords,
        profile,
        source_code,
    )
    updated = apply_actions(with_logger, actions)

    result = {
        "class_file": str(class_file),
        "parse_mode": parse_mode,
        "class_context": {
            "name": class_context.get("name"),
            "role": class_context.get("role"),
            "base_path": class_context.get("base_path"),
        },
        "method_summaries": summarize_methods(methods, method_contexts),
        "inserted_log_count": len(actions),
        "logger_changes": logger_hits,
        "rule_hits": rule_hits,
        "insertions": [
            {
                "line": a.line_index + 1,
                "reason": a.reason,
                "content": a.content.strip(),
            }
            for a in actions
        ],
    }

    if mode == "patch":
        write_lines(class_file, updated)
    else:
        result["diff"] = unified_diff(original, updated, str(class_file))

    return result


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="V2.1 auto SLF4J logging")
    p.add_argument("--class-file", help="Single Java file path")
    p.add_argument("--class-files", help="Comma-separated Java file paths")
    p.add_argument("--class-name", help="Single class name, e.g. OfferService")
    p.add_argument("--class-names", help="Comma-separated class names")
    p.add_argument("--project-root", default=".", help="Project root for class-name resolution")
    p.add_argument("--conflict-strategy", choices=["prompt", "first", "all", "skip", "fail"], default="prompt")
    p.add_argument("--keywords", required=True, help="Comma-separated keywords")
    p.add_argument("--profile", required=True, help="Profile JSON/YAML path")
    p.add_argument("--mode", choices=["suggest", "patch"], default="suggest")
    p.add_argument("--report", help="Write JSON report to file")
    return p


def main() -> int:
    args = build_parser().parse_args()

    keywords = parse_csv_arg(args.keywords)
    if not keywords:
        print("[ERROR] keywords must not be empty", file=sys.stderr)
        return 2

    profile = load_profile(Path(args.profile))

    targets: List[Path] = []
    target_errors: Dict[str, str] = {}
    target_conflicts: Dict[str, List[str]] = {}

    # files
    for f in [args.class_file, *parse_csv_arg(args.class_files)]:
        if not f:
            continue
        p = Path(f).resolve()
        if not p.exists() or p.suffix.lower() != ".java":
            target_errors[str(f)] = "invalid java file"
            continue
        targets.append(p)

    # class names
    class_names: List[str] = []
    if args.class_name:
        class_names.append(args.class_name)
    class_names.extend(parse_csv_arg(args.class_names))

    if class_names:
        resolved, errors, conflicts = resolve_class_names(
            Path(args.project_root).resolve(),
            class_names,
            args.conflict_strategy,
        )
        targets.extend(resolved)
        target_errors.update(errors)
        target_conflicts.update(conflicts)

    # dedupe
    uniq: List[Path] = []
    seen: Set[str] = set()
    for t in targets:
        key = str(t)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(t)
    targets = uniq

    if not targets:
        print("[ERROR] no valid class target. provide --class-file/--class-files or --class-name/--class-names", file=sys.stderr)
        if target_errors or target_conflicts:
            print(
                json.dumps(
                    {"target_errors": target_errors, "target_conflicts": target_conflicts},
                    ensure_ascii=False,
                    indent=2,
                ),
                file=sys.stderr,
            )
        return 2

    results: List[Dict] = []
    for t in targets:
        try:
            results.append(process_file(t, keywords, profile, args.mode))
        except Exception as exc:
            results.append({
                "class_file": str(t),
                "error": str(exc),
            })

    report = {
        "version": "v2.1",
        "mode": args.mode,
        "profile": profile.get("profile", "unknown"),
        "keywords": keywords,
        "target_count": len(targets),
        "target_errors": target_errors,
        "target_conflicts": target_conflicts,
        "results": results,
    }

    if args.mode == "suggest":
        for item in results:
            if "diff" in item:
                print(item["diff"])
                print("\n")

    print("--- REPORT ---")
    print(json.dumps(report, ensure_ascii=False, indent=2))

    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
