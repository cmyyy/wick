# 为什么要有 setup.py（#163）：平铺布局在 pyproject 里表达不出来。
#
# 模块直接躺在 src/ 下（没有 wick/ 包），代码用 `Path(__file__).parent` 找面板和
# prompt 模板，所以这两样非 .py 必须落在 site-packages 根、和模块并排。可行的写法
# 只有 `packages=[""]`——把 src/ 本身当成「根包」——而这种空串包名过不了 pyproject
# 的 schema 校验（`tool.setuptools.packages` 只收合法的模块名）。元数据仍在
# pyproject.toml，这里只补包布局和运行时数据文件。
from setuptools import setup

setup(
    package_dir={"": "src"},  # 平铺布局：包名相对 src/ 解析
    packages=["", "sources"],
    py_modules=[
        "actions",
        "agent",
        "cli",
        "config",
        "db",
        "discover",
        "outbox",
        "progress",
        "sandbox",
        "server",
        "worker",
    ],
    package_data={"": ["panel.html", "prompts/*.md"]},
)
