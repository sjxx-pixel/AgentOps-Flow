import ast
from fnmatch import fnmatchcase
import json
from pathlib import PurePosixPath
import re
import tomllib
from typing import Any

import yaml

from app.adapters.protocols import SourceFile, StackProfile
from app.core.context import AccessContext

STACK_FIELDS = (
    "languages",
    "frameworks",
    "package_managers",
    "test_runners",
    "container_manifests",
)
PYTHON_TOOLS = {
    "fastapi": ("frameworks", "FastAPI"),
    "flask": ("frameworks", "Flask"),
    "litestar": ("frameworks", "Litestar"),
    "streamlit": ("frameworks", "Streamlit"),
    "gradio": ("frameworks", "Gradio"),
    "chainlit": ("frameworks", "Chainlit"),
    "langchain": ("frameworks", "LangChain"),
    "langchain-core": ("frameworks", "LangChain"),
    "langgraph": ("frameworks", "LangGraph"),
    "llama-index": ("frameworks", "LlamaIndex"),
    "llama-index-core": ("frameworks", "LlamaIndex"),
    "pydantic-ai": ("frameworks", "PydanticAI"),
    "pydantic-ai-slim": ("frameworks", "PydanticAI"),
    "openai-agents": ("frameworks", "OpenAI Agents"),
    "crewai": ("frameworks", "CrewAI"),
    "autogen": ("frameworks", "AutoGen"),
    "autogen-agentchat": ("frameworks", "AutoGen"),
    "autogen-core": ("frameworks", "AutoGen"),
    "pyautogen": ("frameworks", "AutoGen"),
    "dspy": ("frameworks", "DSPy"),
    "dspy-ai": ("frameworks", "DSPy"),
    "agno": ("frameworks", "Agno"),
    "smolagents": ("frameworks", "Smolagents"),
    "haystack-ai": ("frameworks", "Haystack"),
    "semantic-kernel": ("frameworks", "Semantic Kernel"),
    "mcp": ("frameworks", "MCP"),
    "fastmcp": ("frameworks", "MCP"),
    "mem0ai": ("frameworks", "Mem0"),
    "litellm": ("frameworks", "LiteLLM"),
    "dify": ("frameworks", "Dify API"),
    "dify-client": ("frameworks", "Dify API"),
    "deepeval": ("frameworks", "DeepEval"),
    "pytest": ("test_runners", "Pytest"),
}
JS_TOOLS = {
    "vue": ("frameworks", "Vue"),
    "react": ("frameworks", "React"),
    "next": ("frameworks", "Next.js"),
    "nuxt": ("frameworks", "Nuxt"),
    "hono": ("frameworks", "Hono"),
    "@nestjs/core": ("frameworks", "NestJS"),
    "ai": ("frameworks", "Vercel AI SDK"),
    "@langchain/core": ("frameworks", "LangChain.js"),
    "@langchain/langgraph": ("frameworks", "LangGraph.js"),
    "@mastra/core": ("frameworks", "Mastra"),
    "@modelcontextprotocol/sdk": ("frameworks", "MCP"),
    "llamaindex": ("frameworks", "LlamaIndex.TS"),
    "vitest": ("test_runners", "Vitest"),
    "jest": ("test_runners", "Jest"),
    "@playwright/test": ("test_runners", "Playwright"),
    "mocha": ("test_runners", "Mocha"),
    "typescript": ("languages", "TypeScript"),
    "@types/node": ("frameworks", "Node.js"),
    "express": ("frameworks", "Node.js"),
    "fastify": ("frameworks", "Node.js"),
}
PYTHON_IMPORTS = {
    **{name.replace("-", "_"): finding for name, finding in PYTHON_TOOLS.items()},
    "agents": ("frameworks", "OpenAI Agents"),
    "haystack": ("frameworks", "Haystack"),
    "mem0": ("frameworks", "Mem0"),
}
SOURCE_LANGUAGES = {
    ".py": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
}
PYTHON_LOCKS = {
    "Pipfile": "pip",
    "Pipfile.lock": "pip",
    "poetry.lock": "poetry",
    "uv.lock": "uv",
    "pdm.lock": "pdm",
}
CONDA_MANIFESTS = frozenset(
    {"environment.yml", "environment.yaml", "conda.yml", "conda.yaml"}
)
JS_LOCKS = {
    "package-lock.json": "npm",
    "pnpm-lock.yaml": "pnpm",
    "pnpm-workspace.yaml": "pnpm",
    "yarn.lock": "yarn",
    "bun.lock": "bun",
    "bun.lockb": "bun",
}
KNOWN_JS_PACKAGE_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})
DIFY_ROUTES = ("/v1/chat-messages", "/v1/workflows/run")
AGENT_ROUTE = re.compile(r"/(?:chat|invoke|agent)(?:/|$)")
JS_IMPORT = re.compile(
    r"""(?:\bfrom\s*|^\s*import\s*|\b(?:import|require)\s*\(\s*)['"]([^'"]+)['"]""",
    re.M,
)
JS_AGENT_ROUTE = re.compile(r"""\.\s*(?:post|get|route|put)\s*\(\s*['"]([^'"]+)""")
REQUIREMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?=\s*(?:[<>=~!@;\[#]|$))")
INFRA_SERVICES = frozenset(
    {
        "mysql",
        "mariadb",
        "postgres",
        "postgresql",
        "db",
        "database",
        "redis",
        "mongo",
        "mongodb",
        "milvus",
        "etcd",
        "minio",
        "rabbitmq",
        "kafka",
        "elasticsearch",
        "opensearch",
        "qdrant",
        "weaviate",
        "chromadb",
    }
)
ENTRY_SERVICE_PRIORITY = (
    "nginx",
    "gateway",
    "proxy",
    "web",
    "frontend",
    "api",
    "backend",
    "app",
    "server",
    "agent",
)


def _parse_port_value(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if 1 <= raw <= 65535 else None
    if isinstance(raw, dict):
        return _parse_port_value(raw.get("target"))
    if not isinstance(raw, str):
        return None
    token = raw.strip().split("/")[0].strip()
    if not token:
        return None
    # Handle [::1]:8080:80, 127.0.0.1:8080:80, ${PORT:-8080}:3000, or 8000
    last = token.rsplit(":", 1)[-1].split("-", 1)[0].strip()
    if last.isdecimal():
        port = int(last)
        if 1 <= port <= 65535:
            return port
    return None


def _dockerfile_ports(text: str) -> list[int]:
    joined = re.sub(r"\\\r?\n", " ", text)
    ports: list[int] = []
    for raw_line in joined.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line.upper().startswith("EXPOSE "):
            continue
        for token in line[7:].split():
            port = _parse_port_value(token)
            if port is not None and port not in ports:
                ports.append(port)
    return ports


def _first_valid_port(entries: Any) -> int | None:
    if not isinstance(entries, list):
        return None
    for entry in entries:
        port = _parse_port_value(entry)
        if port is not None:
            return port
    return None


def _collect_compose_services(
    services_map: dict[Any, Any],
) -> tuple[list[str], dict[str, int], set[str]]:
    services: list[str] = []
    service_ports: dict[str, int] = {}
    published_services: set[str] = set()
    for raw_name, cfg in services_map.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        services.append(raw_name)
        if not isinstance(cfg, dict):
            continue
        published_port = _first_valid_port(cfg.get("ports"))
        if published_port is not None:
            service_ports[raw_name] = published_port
            published_services.add(raw_name)
            continue
        exposed_port = _first_valid_port(cfg.get("expose"))
        if exposed_port is not None:
            service_ports[raw_name] = exposed_port
    return services, service_ports, published_services


def _compose_topology(
    text: str,
) -> tuple[list[str], str | None, int | None]:
    try:
        doc = yaml.safe_load(text)
    except (yaml.YAMLError, RecursionError, ValueError):
        return [], None, None
    if not isinstance(doc, dict):
        return [], None, None
    services_map = doc.get("services")
    if not isinstance(services_map, dict) or not services_map:
        return [], None, None
    services, service_ports, published_services = _collect_compose_services(services_map)
    if not services:
        return [], None, None
    app_candidates = [s for s in services if s.lower() not in INFRA_SERVICES] or services
    prioritized = sorted(
        app_candidates,
        key=lambda s: (
            0 if s in published_services else 1,
            next(
                (
                    idx
                    for idx, prefix in enumerate(ENTRY_SERVICE_PRIORITY)
                    if s.lower() == prefix or s.lower().startswith(prefix + "-") or s.lower().endswith("-" + prefix)
                ),
                len(ENTRY_SERVICE_PRIORITY),
            ),
            services.index(s),
        ),
    )
    entry = prioritized[0]
    port = service_ports.get(entry) or next(
        (service_ports[candidate] for candidate in prioritized if candidate in service_ports),
        None,
    )
    return services, entry, port


def _python_dependencies(values: Any) -> set[str]:
    if not isinstance(values, (list, dict)):
        return set()
    return {
        re.sub(r"[-_.]+", "-", match[0]).lower()
        for value in values
        if isinstance(value, str)
        if (match := REQUIREMENT.match(value.strip()))
    }


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _python_source(text: str) -> tuple[set[tuple[str, str]], bool, bool]:
    findings: set[tuple[str, str]] = set()
    try:
        tree = ast.parse(text)
    except (SyntaxError, RecursionError, ValueError):
        return findings, False, False

    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imports.add(node.module.split(".")[0])
    findings.update(PYTHON_IMPORTS[name] for name in imports if name in PYTHON_IMPORTS)

    is_http_app = bool(
        imports.intersection({"fastapi", "flask", "starlette", "aiohttp", "django"})
    )
    is_http_client = bool(
        imports.intersection({"httpx", "requests", "aiohttp", "urllib"})
    )
    has_runner = False
    has_test = False
    has_agent_route = False
    has_agent_schema = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            fields = {
                field.target.id
                for field in node.body
                if isinstance(field, ast.AnnAssign)
                and isinstance(field.target, ast.Name)
            }
            has_agent_schema |= bool(
                fields.intersection({"intent", "tool_calls", "tools"})
            )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            has_runner |= node.name in {"main", "run", "evaluate", "run_eval"}
            has_test |= node.name.startswith("test_")
            for decorator in node.decorator_list:
                if isinstance(decorator, ast.Call) and isinstance(
                    decorator.func, ast.Attribute
                ):
                    if decorator.func.attr in {
                        "post",
                        "get",
                        "put",
                        "route",
                        "api_route",
                    }:
                        has_agent_route |= any(
                            isinstance(value, ast.Constant)
                            and isinstance(value.value, str)
                            and bool(AGENT_ROUTE.search(value.value))
                            for value in decorator.args
                        )
        elif isinstance(node, ast.Call) and is_http_client:
            if isinstance(node.func, ast.Attribute) and node.func.attr in {
                "post",
                "request",
                "urlopen",
            }:
                values = [*node.args, *(keyword.value for keyword in node.keywords)]
                if any(
                    isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                    and any(route in value.value for route in DIFY_ROUTES)
                    for arg in values
                    for value in ast.walk(arg)
                ):
                    findings.add(("frameworks", "Dify API"))
    if is_http_app and (has_agent_route or has_agent_schema):
        findings.add(("frameworks", "HTTP API Agent"))
    return findings, has_runner, has_test


def _js_source(text: str) -> set[tuple[str, str]]:
    source = re.sub(r"(?m)^\s*//[^\n]*|/\*[\s\S]*?\*/", "", text)
    imports = set(JS_IMPORT.findall(source))
    findings = {
        JS_TOOLS[package]
        for name in imports
        if (package := name.split("/")[0]) in JS_TOOLS
    }
    for name in imports:
        if name.startswith("node:") or name in {
            "http",
            "https",
            "fs",
            "path",
            "node-fetch",
        }:
            findings.add(("frameworks", "Node.js"))
    if imports.intersection({"dify", "dify-client", "@dify/sdk"}) or (
        any(route in source for route in DIFY_ROUTES)
        and re.search(r"\bfetch\s*\(|\baxios\s*\.\s*(?:post|request)\s*\(", source)
    ):
        findings.add(("frameworks", "Dify API"))
    if imports.intersection({"express", "fastify", "node:http", "http"}) and any(
        AGENT_ROUTE.search(route) for route in JS_AGENT_ROUTE.findall(source)
    ):
        findings.add(("frameworks", "HTTP API Agent"))
    return findings


def _parse_pyproject_manifest(
    text: str, neighbors: set[str]
) -> tuple[set[tuple[str, str]], set[str]]:
    findings: set[tuple[str, str]] = {("languages", "Python")}
    dependencies: set[str] = set()
    doc = tomllib.loads(text)
    project = _mapping(doc.get("project"))
    tool = _mapping(doc.get("tool"))
    poetry = _mapping(tool.get("poetry"))
    if "pytest" in tool:
        findings.add(("test_runners", "Pytest"))
    if "poetry" in tool:
        findings.add(("package_managers", "poetry"))
    if "uv" in tool:
        findings.add(("package_managers", "uv"))
    if "pdm" in tool:
        findings.add(("package_managers", "pdm"))
    if project and not (
        neighbors.intersection({"uv.lock", "poetry.lock", "pdm.lock"})
        or {"uv", "poetry", "pdm"}.intersection(tool)
    ):
        findings.add(("package_managers", "pip"))
    pdm_dev = _mapping(_mapping(tool.get("pdm")).get("dev-dependencies"))
    for values in (
        project.get("dependencies"),
        *_mapping(project.get("optional-dependencies")).values(),
        *_mapping(doc.get("dependency-groups")).values(),
        *pdm_dev.values(),
        poetry.get("dependencies"),
        poetry.get("dev-dependencies"),
        *(
            _mapping(group).get("dependencies")
            for group in _mapping(poetry.get("group")).values()
        ),
        doc.get("packages"),
        doc.get("dev-packages"),
    ):
        dependencies.update(_python_dependencies(values))
    return findings, dependencies


def _detect_js_test_script(test_script: str) -> str | None:
    if "vitest" in test_script:
        return "Vitest"
    if "jest" in test_script:
        return "Jest"
    if "playwright" in test_script:
        return "Playwright"
    if "mocha" in test_script:
        return "Mocha"
    if "bun test" in test_script or "--test" in test_script:
        return "Node Test"
    return None


def _parse_package_json_manifest(text: str, neighbors: set[str]) -> set[tuple[str, str]]:
    findings: set[tuple[str, str]] = set()
    doc = _mapping(json.loads(text))
    for key in (
        "dependencies",
        "devDependencies",
        "peerDependencies",
        "optionalDependencies",
    ):
        findings.update(
            JS_TOOLS[dep] for dep in _mapping(doc.get(key)) if dep in JS_TOOLS
        )
    packages = set().union(
        *(
            _mapping(doc.get(key))
            for key in ("dependencies", "devDependencies", "peerDependencies")
        )
    )
    if packages.intersection({"dify", "dify-client", "@dify/sdk"}):
        findings.add(("frameworks", "Dify API"))
    package_manager = doc.get("packageManager")
    pm_head = (
        package_manager.partition("@")[0].strip()
        if isinstance(package_manager, str)
        else ""
    )
    if pm_head in KNOWN_JS_PACKAGE_MANAGERS:
        findings.add(("package_managers", pm_head))
    elif not neighbors.intersection(JS_LOCKS):
        findings.add(("package_managers", "npm"))
    runner = _detect_js_test_script(
        str(_mapping(doc.get("scripts")).get("test") or "").lower()
    )
    if runner:
        findings.add(("test_runners", runner))
    if "node" in _mapping(doc.get("engines")):
        findings.add(("frameworks", "Node.js"))
    return findings


def _is_dockerfile_name(name: str) -> bool:
    low = name.lower()
    return fnmatchcase(name, "Dockerfile*") or fnmatchcase(low, "*.dockerfile")


def _manifest_by_filename(name: str) -> set[tuple[str, str]]:
    findings: set[tuple[str, str]] = set()
    low = name.lower()
    if name == "Jenkinsfile":
        findings.add(("container_manifests", "Jenkinsfile"))
    if _is_dockerfile_name(name):
        findings.add(("container_manifests", "Dockerfile"))
    if _is_compose_filename(name):
        findings.add(("container_manifests", "Docker Compose"))
    if name in PYTHON_LOCKS:
        findings.update(
            {("languages", "Python"), ("package_managers", PYTHON_LOCKS[name])}
        )
    if low in CONDA_MANIFESTS:
        findings.update({("languages", "Python"), ("package_managers", "conda")})
    if name in {"setup.py", "setup.cfg"}:
        findings.update({("languages", "Python"), ("package_managers", "pip")})
    if name in JS_LOCKS:
        findings.add(("package_managers", JS_LOCKS[name]))
    if name == ".python-version":
        findings.add(("languages", "Python"))
    if name in {"pytest.ini", "tox.ini"}:
        findings.add(("test_runners", "Pytest"))
    for pattern, runner in (
        ("vitest.config.*", "Vitest"),
        ("jest.config.*", "Jest"),
        ("playwright.config.*", "Playwright"),
    ):
        if fnmatchcase(low, pattern):
            findings.add(("test_runners", runner))
    return findings


def _is_compose_filename(name: str) -> bool:
    return any(
        fnmatchcase(name, pattern)
        for pattern in ("docker-compose*.y*ml", "compose*.y*ml")
    )


def _conda_dependencies(text: str) -> set[str]:
    doc = yaml.safe_load(text)
    if not isinstance(doc, dict) or not isinstance(doc.get("dependencies"), list):
        return set()
    flat_deps: list[str] = []
    for entry in doc["dependencies"]:
        if isinstance(entry, str):
            flat_deps.append(entry)
        elif isinstance(entry, dict) and isinstance(entry.get("pip"), list):
            flat_deps.extend(x for x in entry["pip"] if isinstance(x, str))
    return _python_dependencies(flat_deps)


def _manifest(
    path: PurePosixPath, text: str, neighbors: set[str]
) -> set[tuple[str, str]]:
    name = path.name
    findings = _manifest_by_filename(name)
    dependencies: set[str] = set()
    try:
        if fnmatchcase(name, "requirements*.txt"):
            findings.update({("languages", "Python"), ("package_managers", "pip")})
            dependencies.update(_python_dependencies(text.splitlines()))
        elif name in {"pyproject.toml", "Pipfile"}:
            py_findings, py_deps = _parse_pyproject_manifest(text, neighbors)
            findings.update(py_findings)
            dependencies.update(py_deps)
        elif name in {"setup.py", "setup.cfg"}:
            quoted_reqs = re.findall(
                r"""['"]([A-Za-z0-9][A-Za-z0-9_.-]*\s*(?:[<>=~!][^'"]*)?)['"]""", text
            )
            dependencies.update(_python_dependencies(quoted_reqs))
        elif name.lower() in CONDA_MANIFESTS:
            dependencies.update(_conda_dependencies(text))
        elif name == "package.json":
            findings.update(_parse_package_json_manifest(text, neighbors))
    except (ValueError, RecursionError, yaml.YAMLError):
        pass
    findings.update(PYTHON_TOOLS[dep] for dep in dependencies if dep in PYTHON_TOOLS)
    return findings


def _detect_source_findings(
    path: PurePosixPath, text: str, datasets: set[PurePosixPath]
) -> set[tuple[str, str]]:
    findings: set[tuple[str, str]] = set()
    if path.suffix in SOURCE_LANGUAGES:
        findings.add(("languages", SOURCE_LANGUAGES[path.suffix]))
    if path.suffix == ".py":
        source_findings, runner, has_test = _python_source(text)
        findings.update(source_findings)
        is_deepeval_suite = (
            has_test
            and ("frameworks", "DeepEval") in source_findings
            and (
                "tests" in path.parts
                or "eval" in path.parts
                or path.name.startswith("test_")
            )
        )
        eval_root = next(
            (parent for parent in path.parents if parent.name == "eval"), None
        )
        if is_deepeval_suite or (
            runner
            and eval_root
            and any(
                dataset.is_relative_to(eval_root)
                or dataset.parent == eval_root.parent
                for dataset in datasets
            )
        ):
            findings.add(("frameworks", "Evaluation Script"))
    elif path.suffix in SOURCE_LANGUAGES:
        findings.update(_js_source(text))
    return findings


def _is_primary_compose(path: PurePosixPath) -> bool:
    return path.parent == PurePosixPath(".") and path.name in {
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yaml",
        "compose.yml",
    }


def _is_dataset(file: SourceFile) -> bool:
    if not file.path.endswith(".jsonl"):
        return False
    line = next((line for line in file.content.splitlines() if line.strip()), b"")
    try:
        return isinstance(json.loads(line), dict)
    except (ValueError, RecursionError):
        return False


class RuleBasedProjectDetector:
    def detect(self, ctx: AccessContext, files: tuple[SourceFile, ...]) -> StackProfile:
        ordered = sorted(files, key=lambda file: file.path)
        neighbors: dict[PurePosixPath, set[str]] = {}
        for file in ordered:
            path = PurePosixPath(file.path)
            neighbors.setdefault(path.parent, set()).add(path.name)
        datasets = {PurePosixPath(file.path) for file in ordered if _is_dataset(file)}
        evidence: list[dict] = []
        categories: dict[str, set[str]] = {field: set() for field in STACK_FIELDS}
        compose_files: list[str] = []
        compose_services: list[str] = []
        dockerfile_ports: list[tuple[int, str]] = []
        compose_entry: str | None = None
        compose_port: tuple[int, str] | None = None
        for file in ordered:
            path = PurePosixPath(file.path)
            text = file.content.decode("utf-8-sig", errors="replace")
            findings = _manifest(path, text, neighbors[path.parent])
            if _is_dockerfile_name(path.name):
                for port in _dockerfile_ports(text):
                    if all(existing != port for existing, _ in dockerfile_ports):
                        dockerfile_ports.append((port, file.path))
            if _is_compose_filename(path.name):
                compose_files.append(file.path)
                svcs, entry, c_port = _compose_topology(text)
                for svc in svcs:
                    if svc not in compose_services:
                        compose_services.append(svc)
                    evidence.append(
                        {"field": "compose_services", "value": svc, "path": file.path}
                    )
                primary = _is_primary_compose(path)
                if entry and (compose_entry is None or primary):
                    compose_entry = entry
                if c_port is not None and (compose_port is None or primary):
                    compose_port = (c_port, file.path)
            findings.update(_detect_source_findings(path, text, datasets))

            for field, value in sorted(findings):
                categories[field].add(value)
                evidence.append({"field": field, "value": value, "path": file.path})
        chosen_port = 8080
        if compose_port is not None:
            chosen_port = compose_port[0]
            evidence.append(
                {
                    "field": "detected_port",
                    "value": str(compose_port[0]),
                    "path": compose_port[1],
                }
            )
        elif dockerfile_ports:
            chosen_port = dockerfile_ports[0][0]
            evidence.append(
                {
                    "field": "detected_port",
                    "value": str(dockerfile_ports[0][0]),
                    "path": dockerfile_ports[0][1],
                }
            )
        compose_files_sorted = sorted(
            compose_files,
            key=lambda p: (
                0
                if p
                in {
                    "docker-compose.yml",
                    "docker-compose.yaml",
                    "compose.yaml",
                    "compose.yml",
                }
                else 1,
                p,
            ),
        )
        return StackProfile(
            languages=tuple(sorted(categories["languages"])),
            frameworks=tuple(sorted(categories["frameworks"])),
            package_managers=tuple(sorted(categories["package_managers"])),
            test_runners=tuple(sorted(categories["test_runners"])),
            container_manifests=tuple(sorted(categories["container_manifests"])),
            evidence=tuple(evidence),
            compose_files=tuple(compose_files_sorted),
            compose_services=tuple(compose_services),
            detected_port=chosen_port,
            entry_service=compose_entry,
        )
