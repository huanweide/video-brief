"""判别测试：独立 clone 后按 README 第一步必须能加载字幕提取器。

现有 tests/test_video_brief.py 把 load_extractor mock 掉了，67 个测试全绿
也掩盖了「仓库从未分发它依赖的 skill 版脚本」这个真缺陷。本测试不 mock，
真加载 vendor 脚本并校验 video_brief 实际调用的 5 个接口。

baseline（旧代码，无 vendor）：RuntimeError — 找不到脚本。
candidate（修复后）：真加载成功 + 5 接口齐全 + 环境变量覆盖仍生效。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import video_brief as vb  # noqa: E402

REQUIRED_API = [
    "http_get", "get_video_info", "get_subtitle_list", "extract", "save_output",
]


class VendorExtractorTest(unittest.TestCase):
    def test_load_extractor_real(self):
        """真加载——不 mock。独立 clone 无兄弟仓也应成功。"""
        mod = vb.load_extractor()
        for fn in REQUIRED_API:
            self.assertTrue(callable(getattr(mod, fn, None)),
                            f"vendor 提取器缺 video_brief 依赖的接口: {fn}")

    def test_vendor_path_is_inside_repo(self):
        """默认解析出的路径应是仓内 vendor，不依赖外部 skill 目录。"""
        path = vb.EXTRACTOR_PY
        self.assertIsNotNone(path, "EXTRACTOR_PY 为 None（独立 clone 找不到依赖）")
        self.assertTrue(os.path.isfile(path), f"解析路径不存在: {path}")
        self.assertIn("vendor", path.replace("\\", "/"), f"未走仓内 vendor: {path}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
