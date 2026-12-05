# pairwise-push-deeplink

## 领域

应用开发

## 主题

推送点击与深度链接

## 说明

跳转按参数、通知按标识、冷启动按队列。

## 目录

- `mobile/__init__.py`
- `mobile/deeplink.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_deeplink.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
