"""Deterministic checks for input grammars that declare a rooted tree by records."""

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class RootedTreeRecords:
    width: int
    node: int
    children: tuple[int, int]
    null_tokens: frozenset[str]

    def error(self, text: str) -> str | None:
        tokens = text.split()
        try:
            count = int(tokens[0])
            if count == 0 and len(tokens) == 1:
                return None
            if count < 1 or len(tokens) != 2 + self.width * count:
                return "Node count disagrees with the number of fields."
            root = int(tokens[1])
            nodes: dict[int, list[int]] = {}
            parents: set[int] = set()
            for start in range(2, len(tokens), self.width):
                vertex = int(tokens[start + self.node])
                if vertex in nodes:
                    return f"Vertex {vertex} is defined more than once."
                children = []
                for field in self.children:
                    token = tokens[start + field]
                    if token in self.null_tokens:
                        continue
                    child = int(token)
                    if child == vertex:
                        return f"Vertex {vertex} is its own child."
                    if child in parents:
                        return f"Vertex {child} is named as a child more than once."
                    parents.add(child)
                    children.append(child)
                nodes[vertex] = children
        except (ValueError, IndexError):
            return "Invalid count, root, or vertex identifier."
        if root not in nodes or root in parents:
            return "The declared root must be a defined vertex with no parent."
        if not parents <= nodes.keys():
            return "A child identifier has no vertex record."
        seen = {root}
        pending = [root]
        while pending:
            for child in nodes[pending.pop()]:
                if child in seen:
                    return "The child links contain a cycle."
                seen.add(child)
                pending.append(child)
        if len(seen) != count:
            return "Not every vertex is reachable from the root."
        return None

    def invalid_probes(self, samples: tuple[str, ...]) -> tuple[str, ...]:
        for sample in samples:
            tokens = list(re.finditer(r"\S+", sample))

            def replace_token(index: int, value: str) -> str:
                start, end = tokens[index].span()
                return sample[:start] + value + sample[end:]

            for start in range(2, len(tokens), self.width):
                for index in self.children:
                    child = tokens[start + index].group()
                    if child not in self.null_tokens:
                        other = self.children[1] if index == self.children[0] else self.children[0]
                        return replace_token(1, child), replace_token(start + other, child)
        return ()


def detect_tree_records(contract: str, samples: tuple[str, ...]) -> RootedTreeRecords | None:
    guaranteed = re.search(
        r"(?:гарантируется|guaranteed)[^.!?\n]{0,180}(?:бинарн\w+\s+дерев\w*|binary tree)", contract, re.I,
    )
    if not guaranteed or not re.search(r"\b(?:root|корн\w*|корен\w*)\b", contract, re.I):
        return None
    null = frozenset(re.findall(r"`(null|nil|None|NULL|NIL)`", contract))
    if not null:
        return None
    identifiers = {"id", "index", "number", "node", "vertex", "номер", "вершина"}
    for record in re.findall(r"`([^`\n]{3,100})`", contract):
        fields = record.casefold().split()
        ids = [i for i, field in enumerate(fields) if field in identifiers]
        if len(ids) != 1 or "left" not in fields or "right" not in fields:
            continue
        schema = RootedTreeRecords(len(fields), ids[0], (fields.index("left"), fields.index("right")), null)
        if any(len(sample.split()) > 2 for sample in samples) and all(schema.error(sample) is None for sample in samples):
            return schema
    return None
