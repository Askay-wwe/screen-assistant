"""LaTeX в обычный текст: окно ответа формулы не рисует, а локальные модели их присылают."""
from __future__ import annotations

import re

_SYMBOLS = {
    "cdot": "·", "times": "×", "div": "÷", "pm": "±", "mp": "∓", "approx": "≈", "neq": "≠",
    "ne": "≠", "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥", "ll": "≪", "gg": "≫",
    "equiv": "≡", "sim": "~", "propto": "∝", "infty": "∞", "to": "→", "rightarrow": "→",
    "Rightarrow": "⇒", "implies": "⇒", "Leftrightarrow": "⇔", "iff": "⇔", "leftarrow": "←",
    "int": "∫", "iint": "∬", "oint": "∮", "sum": "∑", "prod": "∏", "partial": "∂",
    "nabla": "∇", "in": "∈", "notin": "∉", "subset": "⊂", "cup": "∪", "cap": "∩",
    "forall": "∀", "exists": "∃", "parallel": "∥", "perp": "⊥", "angle": "∠", "circ": "°",
    "degree": "°", "ldots": "…", "dots": "…", "cdots": "…", "therefore": "∴", "prime": "′",
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε",
    "zeta": "ζ", "eta": "η", "theta": "θ", "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ",
    "nu": "ν", "xi": "ξ", "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ", "phi": "φ",
    "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω", "Gamma": "Γ", "Delta": "Δ",
    "Theta": "Θ", "Lambda": "Λ", "Pi": "Π", "Sigma": "Σ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
    "quad": "  ", "qquad": "    ", "left": "", "right": "", "displaystyle": "", "limits": "",
    "big": "", "Big": "", "bigg": "", "Bigg": "",
}
_SUP = str.maketrans("0123456789+-=()ni", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ")
_SUB = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")
_GROUP = r"\{((?:[^{}]|\{[^{}]*\})*)\}"  # {…}, внутри допускается один уровень скобок

# Код в ``` ``` и ` ` не трогаем
_CODE = re.compile(r"(```.*?(?:```|\Z)|`[^`\n]*`)", re.S)
_MATH = re.compile(
    r"\\\[(.+?)\\\]|\$\$(.+?)\$\$|\\\((.+?)\\\)|(?<![\\$\w])\$(?=\S)([^$\n]+?)(?<=\S)\$(?![\d$])",
    re.S)


def _wrap(s: str) -> str:
    s = s.strip()
    return s if re.fullmatch(r"[\w.,°′₀-₉⁰¹²³⁴-⁹]+", s) else f"({s})"


def _script(s: str, table: dict, mark: str) -> str:
    s = s.strip()
    if s in ("°", "′"):
        return s
    if s and all(ord(c) in table for c in s):
        return s.translate(table)
    return mark + (s if len(s) == 1 or (mark == "_" and s.isalnum()) else f"({s})")


def _formula(s: str) -> str:
    s = re.sub(r"\\(?:begin|end)\{[^}]*\}", "", s)
    s = re.sub(r"\\(?:text|mathrm|mathbf|mathit|textbf|operatorname|boxed)\s*" + _GROUP, r"\1", s)
    for _ in range(6):  # вложенные дроби и корни раскрываются изнутри наружу
        old = s
        s = re.sub(r"\\[dt]?frac\s*" + _GROUP + r"\s*" + _GROUP,
                   lambda m: f"{_wrap(_formula(m[1]))}/{_wrap(_formula(m[2]))}", s)
        s = re.sub(r"\\sqrt\s*" + _GROUP, lambda m: "√" + _wrap(_formula(m[1])), s)
        if s == old:
            break
    s = re.sub(r"\\([A-Za-z]+)", lambda m: _SYMBOLS.get(m[1], m[1]), s)
    s = s.replace("\\\\", "\n").replace("&", "")
    s = re.sub(r"\\[,;:! ]", " ", s)
    s = re.sub(r"\^(?:" + _GROUP + r"|(\S))", lambda m: _script(m[1] or m[2] or "", _SUP, "^"), s)
    s = re.sub(r"_(?:" + _GROUP + r"|(\S))", lambda m: _script(m[1] or m[2] or "", _SUB, "_"), s)
    s = re.sub(r"\\([{}%$#_&])", r"\1", s.replace("{", "").replace("}", ""))
    return re.sub(r"[ \t]+", " ", s).strip()


def _math(m: re.Match) -> str:
    block = m[1] or m[2]
    text = _formula(block or m[3] or m[4])
    if not block:
        # «$5 и $» это деньги, а не формула
        if m[4] and not re.search(r"[\\^_=+*/<>]|^[A-Za-z]\w{0,2}$", m[4]):
            return m[0]
        return _escape(text)
    # отступ строки сохраняется, поэтому формула остаётся внутри пункта списка
    return _escape("  \n".join(line.strip() for line in text.splitlines() if line.strip()))


def _escape(s: str) -> str:
    return re.sub(r"([*_])", r"\\\1", s)


def latex_to_text(text: str) -> str:
    parts = _CODE.split(text)
    return "".join(p if i % 2 else _MATH.sub(_math, p) for i, p in enumerate(parts))
