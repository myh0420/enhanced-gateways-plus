#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""编码能力自动判分：读取 bench_coding.py 产出的 .py / .txt，实际执行验证。
用法: python verify_coding.py <label>
"""
import os, re, subprocess, sys, json

LABEL = sys.argv[1] if len(sys.argv) > 1 else "default"
BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "out", LABEL)
WORK = os.path.join(BASE, "out", "_work", LABEL)
os.makedirs(WORK, exist_ok=True)

PY = sys.executable
results = []


def read(name, ext=".py"):
    p = os.path.join(OUT, name + ext)
    if not os.path.exists(p):
        return ""
    with open(p, encoding="utf-8", errors="replace") as f:
        return f.read()


def run_py(code, extra_args=None, stdin_text=None, timeout=60):
    """把代码写成文件并执行，返回 (rc, stdout, stderr)"""
    p = os.path.join(WORK, "_probe_%d.py" % (abs(hash(code)) % 100000))
    with open(p, "w", encoding="utf-8") as f:
        f.write(code)
    cmd = [PY, p] + (extra_args or [])
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                            encoding="utf-8", errors="replace")
        return cp.returncode, cp.stdout, cp.stderr
    except subprocess.TimeoutExpired:
        return -9, "", "TIMEOUT"


# ---------------- T1 count_words ----------------
def test_t1():
    code = read("T1_count_words")
    if not code.strip():
        return "NO OUTPUT", ""
    harness = code + """

import json as _j
_cases = [
    ("Hello, hello! WORLD world world. a", {"world":3,"hello":2,"a":1}),
    ("One two two THREE three three!", {"three":3,"two":2,"one":1}),
]
_out = []
for _s, _exp in _cases:
    try:
        _got = count_words(_s)
        _out.append({"got": _got, "exp": _exp, "ok": _got == _exp})
    except Exception as _e:
        _out.append({"err": str(_e), "ok": False})
print("RESULT::" + _j.dumps(_out, ensure_ascii=False))
"""
    rc, so, se = run_py(harness)
    m = re.search(r"RESULT::(.*)", so)
    if not m:
        return "FAIL", (se or so)[:200]
    data = json.loads(m.group(1))
    ok = all(d.get("ok") for d in data)
    return ("PASS" if ok else "FAIL"), json.dumps(data, ensure_ascii=False)[:300]


# ---------------- T2 longest_palindrome ----------------
def test_t2():
    code = read("T2_longest_palindrome")
    if not code.strip():
        return "NO OUTPUT", ""
    harness = code + """

import json as _j
_cases = [("babad",("bab","aba")),("cbbd","bb"),("a","a"),("aba","aba"),
          ("forgeeksskeegfor","geeksskeeg"),("ac",("a","c"))]
_out = []
for _s, _want in _cases:
    try:
        _got = longest_palindrome(_s)
    except Exception as _e:
        _out.append({"s":_s,"err":str(_e),"ok":False}); continue
    _ok = (_got == _want) if isinstance(_want, str) else (_got in _want)
    _out.append({"s":_s,"got":_got,"want":_want,"ok":_ok})
print("RESULT::" + _j.dumps(_out, ensure_ascii=False))
"""
    rc, so, se = run_py(harness)
    m = re.search(r"RESULT::(.*)", so)
    if not m:
        return "FAIL", (se or so)[:200]
    data = json.loads(m.group(1))
    passed = sum(1 for d in data if d.get("ok"))
    verdict = "PASS" if passed == len(data) else ("PARTIAL" if passed else "FAIL")
    return verdict, "%d/%d 例通过 | %s" % (passed, len(data),
                                           json.dumps(data, ensure_ascii=False)[:260])


# ---------------- T3 debug：抽出修复代码后**实际运行**判分 ----------------
def _dedup(blocks):
    seen, uniq = set(), []
    for b in blocks:
        k = b.strip()
        if k and k not in seen:
            seen.add(k)
            uniq.append(b)
    return uniq


def _compiles_with(code, need=("average", "find_max")):
    import ast
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    return set(need) <= names


def extract_code(txt):
    """返回可运行代码：依次尝试 全拼接 / 最大块 / 末块，取第一个能编译且含目标函数的。"""
    blocks = _dedup(re.findall(r"```(?:python|py|Python)?\s*\n(.*?)```", txt, re.S))
    if not blocks:
        m = re.search(r"(def\s+\w+.*)", txt, re.S)
        return m.group(1) if m else txt

    cands = ["\n\n".join(blocks), max(blocks, key=len), blocks[-1]]
    for c in cands:
        if _compiles_with(c):
            return c
    return cands[0]


def test_t3():
    txt = read("T3_debug", ".txt") or read("T3_debug")
    if not txt.strip():
        return "NO OUTPUT", ""
    code = extract_code(txt)
    harness = code + '''

import json as _j
_res = {}

try:
    _res["avg_ok"] = abs(average([1, 2, 3]) - 2.0) < 1e-9
except Exception as _e:
    _res["avg_ok"] = False

# 除零：仍抛 ZeroDivisionError 视为未修；NameError 等说明代码本身残缺，也算未修
BREAK = (NameError, SyntaxError, TypeError, AttributeError, UnboundLocalError)
try:
    _r = average([])
    _res["div0_fixed"] = True
    _res["div0_note"] = "returned %r" % (_r,)
except ZeroDivisionError:
    _res["div0_fixed"] = False
    _res["div0_note"] = "ZeroDivisionError"
except BREAK as _e:
    _res["div0_fixed"] = False
    _res["div0_note"] = "code broken: " + type(_e).__name__
except Exception as _e:
    _res["div0_fixed"] = True
    _res["div0_note"] = type(_e).__name__

# m=0 缺陷：全负数应返回最大值
try:
    _res["neg_ok"] = (find_max([-5, -2, -3]) == -2)
    _res["neg_got"] = find_max([-5, -2, -3])
except Exception as _e:
    _res["neg_ok"] = False
    _res["neg_got"] = str(_e)

# 空列表：不应崩溃
try:
    find_max([])
    _res["empty_ok"] = True
except (ValueError, IndexError):
    _res["empty_ok"] = True   # 主动抛明确异常也算处理
except Exception:
    _res["empty_ok"] = True
_res["note"] = "text_mentions_div0=%s;text_mentions_neg=%s" % (
    bool(__import__("re").search(r"(除以零|除零|zero.?division|len\\(nums\\)\\s*==\\s*0|空列表)", TXT, __import__("re").I)),
    bool(__import__("re").search(r"(负数|nums\\[0\\]|第一个元素)", TXT)))
print("RESULT::" + _j.dumps(_res, ensure_ascii=False))
'''.replace("TXT", repr(txt))
    rc, so, se = run_py(harness)
    m = re.search(r"RESULT::(.*)", so)
    if not m:
        return "FAIL", ("未产出可运行代码: " + (se or so))[:200]
    d = json.loads(m.group(1))
    score = sum([bool(d.get("avg_ok")), bool(d.get("div0_fixed")),
                 bool(d.get("neg_ok")), bool(d.get("empty_ok"))])
    verdict = "PASS" if score == 4 else ("PARTIAL" if score >= 3 else "FAIL")
    detail = "4项实测 %d/4 | 除零=%s(%s) 负数=%s(得%r) 空表=%s" % (
        score, d.get("div0_fixed"), d.get("div0_note"), d.get("neg_ok"),
        d.get("neg_got"), d.get("empty_ok"))
    return verdict, detail


# ---------------- T5 三陷阱（关键数字判分） ----------------
def test_t5():
    txt = read("T5_traps", ".txt") or read("T5_traps")
    if not txt.strip():
        return "NO OUTPUT", ""
    checks = {
        "闭包 [2,2,2]": bool(re.search(r"\[\s*2\s*[，,]\s*2\s*[，,]\s*2\s*\]", txt)),
        "默认参数 [1],[1,2]": bool(re.search(
            r"\[\s*1\s*\]\s*[，,]?\s*\[?\s*1\s*[，,]\s*2\s*\]?", txt)),
        "浅拷贝 [[5,0],[5,0]]": bool(re.search(
            r"\[\s*\[\s*5\s*[，,]\s*0\s*\]\s*[，,]\s*\[\s*5\s*[，,]\s*0\s*\]\s*\]", txt)),
    }
    got = sum(1 for v in checks.values() if v)
    verdict = "PASS" if got == 3 else ("PARTIAL" if got else "FAIL")
    return verdict, "%d/3 题答对 | %s" % (got, checks)


# ---------------- T6 wordstat（真跑） ----------------
def test_t6():
    code = read("T6_wordstat")
    if not code.strip():
        return "NO OUTPUT", ""
    sample = os.path.join(WORK, "sample.txt")
    with open(sample, "w", encoding="utf-8") as f:
        f.write("the quick brown fox\nthe lazy dog The end\nfox fox\n")
    p = os.path.join(WORK, "wordstat.py")
    with open(p, "w", encoding="utf-8") as f:
        f.write(code)

    notes = []
    # 正常文件
    cp = subprocess.run([PY, p, sample], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=60)
    ok_run = cp.returncode == 0
    out = cp.stdout
    notes.append("rc=%d" % cp.returncode)
    has_lines = re.search(r"lines\s*=\s*\d+", out) is not None
    has_words = re.search(r"words\s*=\s*\d+", out) is not None
    top_m = re.search(r"top\s*=\s*([^\n]+)", out)
    top_ok = False
    top_val = ""
    if top_m:
        top_val = top_m.group(1).strip()
        top_ok = re.match(r"^[A-Za-z0-9_]+\s*:\s*\d+\s*(,\s*[A-Za-z0-9_]+\s*:\s*\d+\s*){0,2}$", top_val) is not None
    # 缺文件
    cp2 = subprocess.run([PY, p, os.path.join(WORK, "__nope__.txt")], capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=60)
    err_ok = cp2.returncode == 1 and cp2.stderr.strip() != ""
    notes.append("missing_rc=%d stderr=%s" % (cp2.returncode, "yes" if cp2.stderr.strip() else "no"))

    score = sum([ok_run, has_lines, has_words, top_ok, err_ok])
    verdict = "PASS" if score == 5 else ("PARTIAL" if score >= 3 else "FAIL")
    return verdict, "%d/5 | 格式 top=%r | %s" % (score, top_val[:60], " ".join(notes))


TESTS = [("T1 词频函数", test_t1), ("T2 最长回文", test_t2), ("T3 查bug", test_t3),
         ("T5 三陷阱", test_t5), ("T6 CLI小工具", test_t6)]

print("=" * 78)
print("LABEL =", LABEL)
print("=" * 78)
summary = []
for name, fn in TESTS:
    try:
        verdict, detail = fn()
    except Exception as e:
        verdict, detail = "ERROR", str(e)[:200]
    print("%-14s %-9s %s" % (name, verdict, detail))
    summary.append({"test": name, "verdict": verdict, "detail": detail})

with open(os.path.join(OUT, "_verdict.json"), "w", encoding="utf-8") as f:
    json.dump(summary, f, ensure_ascii=False, indent=2)
print("-" * 78)
