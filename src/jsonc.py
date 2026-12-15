"""Edit JSONC values without reformatting the surrounding document."""
import json
import re

from .network import invalid_constant


CONFIG_LIMIT = 16 * 1024 * 1024


def same_json(left, right):
    # Python considers True == 1; OpenCode requires the JSON types to match.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


class Jsonc:
    trivia = re.compile(r"(?:\s+|//[^\r\n]*|/\*[\s\S]*?\*/)*")
    decoder = json.JSONDecoder(parse_constant=invalid_constant)

    def __init__(self, text, paths=None):
        self.text = text
        # Only insertion parents and replacement values need offsets. Avoid
        # indexing every model, variant and array element in a large catalog.
        self.tracked = None if paths is None else {
            path[:depth] for path in paths for depth in range(len(path) + 1)
        }
        self.spans = {}
        self.pos = 0
        self.root = self.value(())
        if self.peek() or not isinstance(self.root, dict):
            raise ValueError("OpenCode 配置必须是一个 JSON/JSONC 对象。")

    def peek(self):
        self.pos = self.trivia.match(self.text, self.pos).end()
        return self.text[self.pos:self.pos + 1]

    def value(self, path):
        token = self.peek()
        start = self.pos
        if token in ("{", "["):
            obj = token == "{"
            value = {} if obj else []
            end = "}" if obj else "]"
            self.pos += 1
            while self.peek() != end:
                if obj:
                    key, self.pos = self.decoder.raw_decode(self.text, self.pos)
                    if not isinstance(key, str) or key in value or self.peek() != ":":
                        raise ValueError(f"配置第 {self.pos} 字符附近的对象键无效或重复。")
                    self.pos += 1
                    value[key] = self.value(path + (key,))
                else:
                    value.append(self.value(path + (len(value),)))
                if self.peek() == end:
                    break
                if self.peek() != ",":
                    raise ValueError(f"配置第 {self.pos} 字符附近缺少逗号。")
                self.pos += 1
            self.pos += 1
        else:
            value, self.pos = self.decoder.raw_decode(self.text, self.pos)
        if self.tracked is None or path in self.tracked:
            self.spans[path] = (start, self.pos)
        return value

    def put(self, path, value):
        obj = self.root
        for depth, key in enumerate(path):
            if not isinstance(obj, dict):
                raise ValueError(f"配置中的 {'.'.join(path[:depth])} 必须是对象。")
            if key not in obj:
                for child in reversed(path[depth + 1:]):
                    value = {child: value}
                start = self.spans[path[:depth]][0]
                prefix = self.indent(start)
                indent = prefix + "  "
                new = self.newline + indent + json.dumps(key) + ": " + self.format(value, indent)
                if obj:
                    new += ","
                elif self.text[start + 1:start + 2] == "}":
                    new += self.newline + prefix
                return self.text[:start + 1] + new + self.text[start + 1:]
            obj = obj[key]
        if same_json(obj, value):
            return self.text
        start, end = self.spans[path]
        return self.text[:start] + self.format(value, self.indent(start)) + self.text[end:]

    @property
    def newline(self):
        return "\r\n" if "\r\n" in self.text else "\n"

    def indent(self, pos):
        return re.match(r"[ \t]*", self.text[self.text.rfind("\n", 0, pos) + 1:pos]).group()

    def format(self, value, indent):
        rendered = json.dumps(value, indent=2, ensure_ascii=False)
        separator = self.newline + indent
        # A long indent repeated for every model can dwarf both inputs.
        # Reject it before expansion; plan() checks the full encoded byte size.
        if len(rendered) + rendered.count("\n") * (len(separator) - 1) > CONFIG_LIMIT:
            raise ValueError("生成的配置超过 16 MiB 限制。")
        return rendered.replace("\n", separator)
