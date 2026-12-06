"""Pact agent（pact-agent）：每个 agent 自己的 A2A 服务。

内网里每个 agent 各跑一份，别人按 Agent Card 找到它、直接 SendMessage 过来。
这一层只补 A2A 没有的东西：把 Pact 信封取出来，按授权书、自主度与信任记录判定。

见仓库根目录 SPEC.md 第 10.3 节与 agent/README.md。
"""

__all__ = ["__version__"]
__version__ = "0.2.0"
