"""非破坏性核对当前应用映射的表、字段和主键，可作为部署前置检查。"""
from sqlalchemy import inspect

from . import domain
from .core import Base, engine


def differences() -> list[str]:
    """无参数，比较当前引擎中的实际结构，返回差异字符串列表。连接失败抛 SQLAlchemyError。"""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    errors = []
    for definition in Base.metadata.sorted_tables:
        name = definition.name
        if name not in tables:
            errors.append(f"缺表 {name}")
            continue
        columns = {c["name"]: c for c in inspector.get_columns(name)}
        for column in definition.columns:
            field = columns.get(column.name)
            if field is None:
                errors.append(f"缺列 {name}.{column.name}")
            elif bool(field["nullable"]) != column.nullable:
                errors.append(f"空值约束不同 {name}.{column.name}")
            elif engine.dialect.name == "postgresql":
                # 比较方言反射后的数据库类型，防止升级后新应用读取到旧精度或旧向量维数。
                wanted = column.type.compile(dialect=engine.dialect)
                found = field["type"].compile(dialect=engine.dialect)
                # PostgreSQL 将无精度的 FLOAT 定义为双精度，反射时使用其标准别名。
                if wanted == "FLOAT":
                    wanted = "DOUBLE PRECISION"
                if wanted != found:
                    errors.append(f"类型不同 {name}.{column.name}，期望 {wanted}，实际 {found}")
        if list(definition.primary_key.columns.keys()) != inspector.get_pk_constraint(name)["constrained_columns"]:
            errors.append(f"主键不同 {name}")
    return errors


if __name__ == "__main__":
    failures = differences()
    if failures:
        raise SystemExit("\n".join(failures))
    print(f"已核对 {len(Base.metadata.tables)} 张业务表及其列、空值约束和主键。")
