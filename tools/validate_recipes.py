#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""菜谱数据校验 CLI（B1）。与运行时共用同一套规则（app.domain.models）。

用法：
    python tools/validate_recipes.py data/recipes           # 校验目录（跳过 _ 开头）
    python tools/validate_recipes.py a.json b.json          # 校验指定文件
    python tools/validate_recipes.py data/recipes --all     # 含 _ 开头（单测夹具自检）

退出码：0=全部通过；1=存在失败；2=用法错误。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.domain.models import RecipeValidationError  # noqa: E402
from app.domain.recipes import load_recipe  # noqa: E402


def collect_json_files(target: Path, include_underscore: bool):
    if target.is_dir():
        return [p for p in sorted(target.glob("*.json"))
                if include_underscore or not p.name.startswith("_")]
    if target.is_file():
        return [target]
    return None


def main(argv) -> int:
    args = [a for a in argv[1:] if a != "--all"]
    include_underscore = "--all" in argv[1:]
    if not args:
        print("用法: python tools/validate_recipes.py <目录或json文件...> [--all]")
        return 2
    ok = 0
    failures = 0
    for arg in args:
        files = collect_json_files(Path(arg), include_underscore)
        if files is None:
            print("[FAIL] %s: 路径不存在" % arg)
            failures += 1
            continue
        for p in files:
            try:
                r = load_recipe(p)
                print("[OK]   %s  %s（%d 步，tested=%s）"
                      % (p.name, r.name, len(r.steps), "是" if r.tested else "否"))
                ok += 1
            except RecipeValidationError as e:
                print("[FAIL] %s  %s" % (p.name, e))
                failures += 1
    print("---- 共 %d 通过，%d 失败 ----" % (ok, failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
