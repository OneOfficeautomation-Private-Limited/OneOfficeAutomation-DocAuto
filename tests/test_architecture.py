"""Module boundaries of docauto.docflow (4.0, requirement ARC-7). Checked on every build, like the platform's
ArchitectureTest: the package stays split by area and the areas do not grow into each other again."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "docauto" / "docflow"
HELPERS = {"definitions", "library", "checks", "files", "recognition", "suggest"}
PARTS = {"processes", "intake", "processing", "review", "delivery", "insights"}
MAX_LINES = 900


def _imports(path: Path) -> set[str]:
    """Every module a file imports, as written (relative ones keep their dots), including imports inside functions."""
    out = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            out.add("." * node.level + (node.module or ""))
            if node.level == 1 and not node.module:
                out.update("." + a.name for a in node.names)
        elif isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
    return out


def _modules() -> dict[str, Path]:
    return {p.stem: p for p in PKG.glob("*.py") if p.stem != "__init__"}


def test_every_area_has_its_module():
    assert set(_modules()) == HELPERS | PARTS | {"service"}


def test_helpers_never_import_parts_or_the_service():
    for name in HELPERS:
        bad = {i for i in _imports(_modules()[name]) if i.lstrip(".") in PARTS | {"service"} and i.startswith(".")
               and not i.startswith("..")}
        assert not bad, f"{name} imports {bad}"


def test_parts_never_import_each_other():
    for name in PARTS:
        bad = {i for i in _imports(_modules()[name])
               if i.startswith(".") and not i.startswith("..") and i.lstrip(".") in (PARTS | {"service"}) - {name}}
        assert not bad, f"{name} imports {bad}: parts work together through the service (self), not imports"


def test_nothing_in_the_package_imports_the_api():
    for name, path in _modules().items():
        bad = {i for i in _imports(path) if i.lstrip(".").startswith("api") or i.startswith("docauto.api")}
        assert not bad, f"{name} imports the API layer: {bad}"


def test_engines_never_import_the_process_layer():
    for path in (ROOT / "options").glob("*/*/provider.py"):
        bad = {i for i in _imports(path) if i.startswith("docauto.docflow")}
        assert not bad, f"{path.relative_to(ROOT)} imports {bad}"


def test_modules_stay_small():
    for name, path in _modules().items():
        n = len(path.read_text(encoding="utf-8").splitlines())
        assert n <= MAX_LINES, f"{name}.py has {n} lines (limit {MAX_LINES}): split it by area"


def test_the_service_is_made_of_the_parts_and_no_method_is_defined_twice():
    from docauto.docflow import DocFlowService
    from docauto.docflow import delivery, insights, intake, processes, processing, review
    parts = [processes.ProcessesPart, intake.IntakePart, processing.ProcessingPart, review.ReviewPart,
             delivery.DeliveryPart, insights.InsightsPart]
    assert all(issubclass(DocFlowService, p) for p in parts)
    seen = {}
    for p in parts:
        for name, value in vars(p).items():
            if name.startswith("__"):
                continue
            assert name not in seen, f"{name} is defined in both {seen[name]} and {p.__name__}"
            seen[name] = p.__name__
    own = {n for n in vars(DocFlowService) if not n.startswith("__")}
    assert not own & set(seen), f"defined in the service and a part: {own & set(seen)}"


def test_document_model_v2_only_converts():
    """docauto/document_v2.py turns a stored result into model v2 and nothing else: no service, store, process
    layer or API, so engines, the API and later the plug-in hosts can all use it (ADR-003)."""
    allowed = {"__future__", "re", "typing", "pydantic", ".grounding", ".models"}
    got = _imports(ROOT / "docauto" / "document_v2.py")
    assert got <= allowed, f"document_v2 imports {got - allowed}"
