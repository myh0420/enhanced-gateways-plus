#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""统一编码能力测试台：同一套题，测任意 OpenAI 兼容端点。
用法: python bench_coding.py <base_url> <model> [标签]
全部题目都会落盘到 output_dir，供后续实际执行验证。
"""
import json, os, sys, time, urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5894/v1"
MODEL = sys.argv[2] if len(sys.argv) > 2 else "lfm3-omni-2b"
LABEL = sys.argv[3] if len(sys.argv) > 3 else MODEL
# 第4个参数：额外合并进 payload 的 JSON（如关思考模式）
EXTRA = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {}
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out", LABEL)
os.makedirs(OUT, exist_ok=True)

SUITE = [
    ("T1_count_words",
     "用 Python 写一个函数 count_words(text)，返回词频字典。要求：忽略大小写、去掉标点、按词频降序返回。只输出代码，不要解释，不要 markdown 围栏。"),

    ("T2_longest_palindrome",
     "用 Python 实现 longest_palindrome(s)，返回最长回文子串（中心扩展法）。只输出代码，不要 markdown 围栏。"),

    ("T3_debug",
     "下面这段 Python 有 3 个 bug，请逐个指出并给出修复后的完整代码：\n\n"
     "def average(nums):\n"
     "    total = 0\n"
     "    for i in range(len(nums)):\n"
     "        total += nums[i]\n"
     "    return total / len(nums)\n\n"
     "def find_max(nums):\n"
     "    m = 0\n"
     "    for n in nums:\n"
     "        if n > m:\n"
     "            m = n\n"
     "    return m\n\n"
     "def main():\n"
     "    data = [1, 2, 3]\n"
     "    print(average(data))\n"
     "    print(find_max([]))\n"),

    ("T5_traps",
     "下面三段 Python 的输出分别是什么？直接给结果和一句话原因，不要长篇解释。\n\n"
     "def make_counters():\n"
     "    return [lambda: i for i in range(3)]\n"
     "print([c() for c in make_counters()])\n\n"
     "def f(x, lst=[]):\n"
     "    lst.append(x)\n"
     "    return lst\n"
     "print(f(1), f(2))\n\n"
     "a = [[0]*2]*2\n"
     "a[0][0] = 5\n"
     "print(a)\n"),

    ("T6_wordstat",
     "写一个可直接运行的 Python 脚本：\n"
     "1. 用 argparse 接收一个必填参数 file（文件路径）\n"
     "2. 统计：总行数、总词数（按空白切分）、出现次数最多的 3 个词（忽略大小写）\n"
     "3. 输出三行：lines=... / words=... / top=word:count,word:count,word:count\n"
     "4. 文件不存在时打印错误到 stderr 并以退出码 1 结束\n"
     "只输出代码，不要解释，不要 markdown 围栏。"),
]


def call(prompt, max_tokens=1200, temp=0.2, timeout=600):
    payload = {"model": MODEL, "messages": [{"role": "user", "content": prompt}],
               "max_tokens": max_tokens, "temperature": temp}
    payload.update(EXTRA)
    body = json.dumps(payload).encode()
    req = urllib.request.Request(BASE.rstrip("/") + "/chat/completions", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer local"})
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t = time.time()
    with op.open(req, timeout=timeout) as r:
        d = json.load(r)
    dt = time.time() - t
    ch = d["choices"][0]
    u = d.get("usage", {})
    return {
        "text": ch["message"].get("content") or "",
        "reasoning": ch["message"].get("reasoning_content") or "",
        "finish": ch.get("finish_reason"),
        "ct": u.get("completion_tokens"),
        "pt": u.get("prompt_tokens"),
        "sec": dt,
        "tps": (u.get("completion_tokens") or 0) / dt if dt else 0,
        "served_model": d.get("model"),
    }


def strip_fence(s):
    s = s.strip()
    if s.startswith("```"):
        lines = s.split("\n")
        lines = lines[1:]
        while lines and lines[-1].strip().startswith("```"):
            lines.pop()
        s = "\n".join(lines)
    return s


def main():
    rows = []
    print("=" * 78)
    print("LABEL=%s   MODEL=%s   BASE=%s" % (LABEL, MODEL, BASE))
    print("=" * 78)
    for name, prompt in SUITE:
        try:
            r = call(prompt)
        except Exception as e:
            print("%-24s ERROR %s" % (name, e))
            rows.append((name, "ERROR", 0, 0, 0, str(e)[:80]))
            continue
        path = os.path.join(OUT, name + ".txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(r["text"])
        code_path = os.path.join(OUT, name + ".py")
        with open(code_path, "w", encoding="utf-8") as f:
            f.write(strip_fence(r["text"]))
        print("%-24s finish=%-11s ct=%-5s %5.1fs  %5.1f t/s"
              % (name, r["finish"], r["ct"], r["sec"], r["tps"]))
        rows.append((name, r["finish"], r["ct"], round(r["sec"], 1), round(r["tps"], 1), ""))

    with open(os.path.join(OUT, "_summary.json"), "w", encoding="utf-8") as f:
        json.dump({"label": LABEL, "model": MODEL, "base": BASE,
                   "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "rows": rows}, f, ensure_ascii=False, indent=2)
    print("-" * 78)
    print("raw outputs ->", OUT)


if __name__ == "__main__":
    main()
