"""Build or verify both standalone shell scripts. No imports from the application."""
import argparse
import ast
from pathlib import Path
import sys
import textwrap


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def bundle(*names):
    """Inline modules in dependency order; keep all standard-library imports."""
    parts = []
    included = set()
    definitions = set()
    for name in names:
        path = SRC / (name + ".py")
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        for node in ast.parse(source, str(path)).body:
            if isinstance(node, ast.ImportFrom) and node.level:
                if (node.level != 1 or node.module not in included
                        or any(alias.asname or alias.name not in definitions for alias in node.names)):
                    raise ValueError(f"{path}:{node.lineno}: unsupported or unresolved relative import")
                lines[node.lineno - 1] = ""
            elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                if node.name in definitions:
                    raise ValueError(f"{path}: duplicate definition {node.name}")
                definitions.add(node.name)
            elif isinstance(node, ast.Assign):
                definitions.update(item.id for item in node.targets if isinstance(item, ast.Name))
        included.add(name)
        parts.append(f"# src/{name}.py\n" + "\n".join(lines).rstrip())
    body = "\n\n\n".join(parts)
    compile(body, "<bundle>", "exec")
    return body


def scripts():
    check = (SRC / "check-python.sh").read_text(encoding="utf-8").rstrip()
    installer = bundle("network", "installer")
    refresh = bundle("network", "environment", "client", "models", "jsonc", "config", "output", "main")
    for template, target, indent in [
        ("command.sh.in", "opencode-local-refresh.sh", ""),
        ("install.sh.in", "install.sh", "    "),
    ]:
        text = (SRC / template).read_text(encoding="utf-8")
        text = text.replace(indent + "@CHECK_PYTHON@", textwrap.indent(check, indent))
        text = text.replace("@INSTALLER@", installer).replace("@REFRESH@", refresh)
        yield ROOT / target, text.encode("utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the checked-in scripts are stale")
    args = parser.parse_args()
    for path, data in scripts():
        if args.check:
            if not path.is_file() or path.read_bytes() != data or not path.stat().st_mode & 0o111:
                sys.exit(f"{path.name} is stale; run python3 -IB tools/build.py")
        else:
            path.write_bytes(data)
            path.chmod(0o755)


if __name__ == "__main__":
    main()
