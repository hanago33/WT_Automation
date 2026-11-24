# encoding: utf-8
"""兼容基线守护：全仓源码必须能被 Python 3.11 解析。

为什么需要这个测试（2026-11-15 真实事故）：
启动器「启动WT自动化总控台.bat」固定用 `py -3.11` 启动，但开发机上装的是
3.14。用 3.14 跑测试时，下面两类只在 3.12+ 合法/存在的写法完全看不出问题，
直到用户在 GUI 里点按钮才炸，而且异常被各入口的 try/except 包成
「XX 模块不可用：f-string: unmatched '('」，看起来像功能坏了：

  1. PEP 701：双引号 f-string 内部复用双引号、表达式内含反斜杠；
  2. `int.is_integer()`：3.12 才给 int 补的方法。

这些都不是「代码风格」问题，而是会让整个模块 import 失败的运行时缺陷。
本测试用 AST 解析（等价于 3.11 的解析器能接受的最小判据）+ 显式 API 扫描，
在任何版本的 Python 下跑都能拦住回归。
"""
import ast
import io
import os
import pathlib
import tokenize
import unittest

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent

# 不参与检查的目录：历史归档、构建产物、第三方。
SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", "dist", "build",
    "_recon_4a", "archive", "release_out",
}

# 内网交付/修复包是打包脚本逐文件复制出来的仓库源码副本（未入库），
# 内容与真实源码相同：再扫一遍只是重复检查，且 int 方法白名单按相对路径锚定，
# 副本路径必然不匹配而被误报为「新增无守卫调用」。真实源码路径仍会被检查。
# 「内网修复_」是同一类补丁包（2026-11-24 首次出现），按同一规则跳过。
_GENERATED_COPY_DIR_PREFIXES = ("内网交付_", "内网修复_")

# 3.12+ 才存在的 int 方法（3.11 下调用即 AttributeError）。
_PY312_INT_METHODS = {"is_integer"}


def _is_generated_copy(parts):
    """parts 为相对路径分段（含文件名）；只看目录段。"""
    return any(part.startswith(_GENERATED_COPY_DIR_PREFIXES) for part in parts[:-1])


def _iter_sources():
    for path in BASE_DIR.rglob("*.py"):
        parts = path.relative_to(BASE_DIR).parts
        if set(parts) & SKIP_DIRS:
            continue
        if _is_generated_copy(parts):
            continue
        yield path


def _fstring_quote_reuse(source, filename):
    """找出 3.11 解析器会拒绝的 f-string（PEP 701 才允许的写法）。

    判据（两种，都必须在 3.11 下报 SyntaxError）：

    1. **相邻且无空白的 STRING token**：3.11 的 tokenizer 遇到
       `f"{foo(a or "")}"` 会把它切成 `f"{foo(a or "` + `")}"` 两个紧邻的
       STRING（因为它在内层引号处提前收尾）。合法写法 `f"a{b}" f"c{d}"`
       与 `"a" "b"` 的 token 之间**必有空白**，据此可区分。

    2. **f-string 表达式段内含反斜杠**：`f"{a.replace('|', '\\|')}"`，
       3.11 报 "f-string expression part cannot include a backslash"。

    不用 `ast.parse` 判定：本测试可能跑在 3.12+ 上，那时解析器会接受
    PEP 701 写法，反而漏检。
    """
    problems = []
    try:
        tokens = [t for t in tokenize.generate_tokens(io.StringIO(source).readline)
                  if t.type not in (tokenize.NL, tokenize.NEWLINE,
                                    tokenize.INDENT, tokenize.DEDENT,
                                    tokenize.COMMENT)]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return problems

    # 判据 1：相邻无空白的 STRING token，且至少一侧是 f-string。
    # 纯普通字符串紧邻（如 samples 录制脚本里的 "{VK_CONTROL down}""{...}"）是合法的
    # 隐式拼接，不能报；只有 3.11 在 f-string 内层引号处提前收尾才会产生
    # 「带 f 前缀的残片 + 紧邻残片」。
    def _is_fstring(token):
        return token.type == tokenize.STRING and \
            token.string.lstrip("rRbBuU").lower().startswith("f")

    for prev, cur in zip(tokens, tokens[1:]):
        if prev.type != tokenize.STRING or cur.type != tokenize.STRING:
            continue
        if prev.end != cur.start:  # 中间有空白 → 合法的隐式拼接
            continue
        if not (_is_fstring(prev) or _is_fstring(cur)):
            continue
        problems.append((prev.start[0], prev.string[:80] + cur.string[:40]))

    # 判据 2：f-string 表达式段内的反斜杠
    for token in tokens:
        if token.type != tokenize.STRING:
            continue
        text = token.string
        if not text.lstrip("rRbBuU").lower().startswith("f"):
            continue
        body = text[1:]
        if not body or body[0] not in "'\"":
            continue
        quote = body[0]
        if body[:3] in ('"""', "'''"):
            continue
        inner = body[1:-1] if body.endswith(quote) else body[1:]
        depth = 0
        for index, char in enumerate(inner):
            if char == "{":
                if index + 1 < len(inner) and inner[index + 1] == "{":
                    continue
                depth += 1
            elif char == "}":
                depth = max(0, depth - 1)
            elif depth > 0 and char == "\\":
                problems.append((token.start[0], text[:80]))
                break
    return problems


def _receiver_is_float_safe(node):
    """接收者是否已确定是 float（`float(x).is_integer()` 在 3.11 下合法）。"""
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id == "float":
            return True
    return False


def _int_method_calls(source):
    """找 `.is_integer()` 这类 3.12+ 专属 int 方法调用（裸调用，未先转 float）。

    `float(x).is_integer()` 放行：float 在 3.11 本来就有 is_integer。
    真正会炸的是接收者可能是 int 的裸调用。
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr not in _PY312_INT_METHODS:
            continue
        if _receiver_is_float_safe(func.value):
            continue
        hits.append((node.lineno, func.attr))
    return hits


class TestPython311Compat(unittest.TestCase):
    def test_all_sources_parse_under_target_syntax(self):
        """3.11 的解析器接受的最小判据：PEP 701 写法必须为零。"""
        offenders = []
        for path in _iter_sources():
            try:
                source = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for lineno, snippet in _fstring_quote_reuse(source, path.name):
                offenders.append("{}:{}  {}".format(
                    path.relative_to(BASE_DIR), lineno, snippet))
        self.assertEqual(
            offenders, [],
            "以下 f-string 用了 PEP 701（Python 3.12+）才允许的写法，"
            "在启动 bat 的 py -3.11 下会 SyntaxError 并让整个模块 import 失败：\n  "
            + "\n  ".join(offenders))

    def test_no_bare_py312_int_method_calls(self):
        """`int.is_integer()` 是 3.12+ 才有；3.11 下裸调用会 AttributeError。

        允许的写法：先 float(...) 转换、或 isinstance(x, float) 守卫。
        这里只拦「接收者明显是 int」的裸调用，因此对已做守卫的调用不报。
        """
        offenders = []
        for path in _iter_sources():
            try:
                source = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            lines = source.splitlines()
            for lineno, attr in _int_method_calls(source):
                code = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
                offenders.append((str(path.relative_to(BASE_DIR)), lineno, attr, code))
        # 已有代码里存在带 float 守卫的合法调用；这里只要求「新增的不出现」，
        # 故以白名单形式固化当前已知合法位置，其余一律失败。
        #
        # 白名单按**源码内容**锚定，不按行号：行号会随任何编辑整体偏移，
        # 曾因为在一个模块上方加了 4 行就让这里误报（2026-11-15 实测）。
        allowed = self._allowed_int_method_sites()
        unexpected = [
            "{}:{}  .{}()  |{}".format(rel, lineno, attr, code)
            for rel, lineno, attr, code in offenders
            if (rel, code) not in allowed]
        self.assertEqual(
            unexpected, [],
            "以下 .is_integer() 调用没有 float 转换/类型守卫，"
            "在 Python 3.11（启动器实际环境）下会 AttributeError：\n  "
            + "\n  ".join(unexpected)
            + "\n\n请改成 float(x).is_integer() 或加 isinstance(x, float) 守卫；"
              "若要新增合法位置，把它加入 _allowed_int_method_sites()。")

    def _allowed_int_method_sites(self):
        """已确认安全的调用点，按 (文件, 该行源码去空白) 锚定。

        用源码内容而不是行号：行号会随任何编辑偏移，导致「改别处、这里红」。
        新增合法调用时，把失败信息里 `|` 后面那行源码原样加进来。
        """
        return {
            # _is_integral 内的 isinstance(value, float) 分支
            ("mup_synthesis_import.py", "return value.is_integer()"),
            # numeric 来自 float 解析
            ("flow_excel_io.py", "if numeric.is_integer():"),
            # number 来自 float 解析
            ("mup_cfd_import.py",
             'if number.is_integer() and "." not in text and "e" not in text.lower():'),
            # 显式 isinstance(value, float)
            ("mup_excel_build.py", "if isinstance(value, float) and value.is_integer():"),
            # value 来自 float 解析
            ("mup_folder_scan.py", "if not value.is_integer():"),
            # parsed 来自 float 解析
            ("mup_folder_scan.py", "if not parsed.is_integer():"),
            # f 来自 float 解析
            ("mup_vault_export.py", "if f.is_integer():"),
        }

    def test_generated_delivery_copies_are_skipped(self):
        """交付包内的源码副本不参与兼容扫描（真实源码路径照常扫描）。"""
        self.assertTrue(_is_generated_copy(
            ("docs", "04-调研与对标", "内网交付_20261123", "files", "mup_excel_build.py")))
        self.assertTrue(_is_generated_copy(
            ("docs", "04-调研与对标", "内网修复_20261124_综合键源回退",
             "files", "mup_synthesis_import.py")))
        self.assertFalse(_is_generated_copy(("内网交付_20261123_结果下载.py",)))
        self.assertFalse(_is_generated_copy(("tests", "test_python311_compat.py")))

    def test_launcher_declares_min_python(self):
        """启动器必须声明兼容基线，且在启动早期校验。"""
        import WT_Launcher
        self.assertTrue(hasattr(WT_Launcher, "MIN_PYTHON"),
                        "WT_Launcher 必须声明 MIN_PYTHON 兼容基线")
        self.assertEqual(tuple(WT_Launcher.MIN_PYTHON[:2]), (3, 11),
                         "兼容基线应与「启动WT自动化总控台.bat」的 py -3.11 一致")
        self.assertTrue(hasattr(WT_Launcher, "_check_python_version"),
                        "启动器必须有版本校验闸（把版本问题直说成版本问题）")
        self.assertTrue(hasattr(WT_Launcher, "_import_error_hint"),
                        "模块 import 失败时必须能提示「像版本问题」")


if __name__ == "__main__":
    unittest.main()
