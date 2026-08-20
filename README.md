# distillation KOL

> 占位仓库，待补充项目说明。

## 简介

TODO：填写项目目标与背景。

## 环境

- Python 3.11+

## 开发

```bash
# 创建虚拟环境
python -m venv .venv
# 激活（PowerShell）
.venv\Scripts\Activate.ps1
# 安装依赖（开发模式）
pip install -e ".[dev]"
```

## 运行测试

```bash
pytest
```

## 每日简报与事实核验

```bash
# 新生成的基础简报默认继续核验客观事实；意见、目标价和技术点位不会被评分
dkol brief --kol yt_blogger --date 2026-08-18
dkol brief --kol yt_blogger --date 2026-08-18 --no-verify

# 仅重新核验已缓存的基础简报，不重新生成简报
dkol verify-brief --kol yt_blogger --date 2026-08-18 --force
```

核验缓存独立保存在 `data/briefing_verifications/<db-hash>/`。设置
`TAVILY_API_KEY` 后才会执行联网搜索；搜索失败不会覆盖或删除基础简报。
