# pairwise-form-conditional

## 领域

应用开发

## 主题

表单联动显隐与必填

## 说明

显隐按值清空、校验按可见字段、联动按选项就绪。

## 目录

- `web/__init__.py`
- `web/formcond.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_formcond.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
