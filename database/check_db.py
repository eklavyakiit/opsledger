
from sqlalchemy import inspect
from database.db import engine

inspector = inspect(engine)

tables = inspector.get_table_names()

print("\nDatabase Tables:")
for table in tables:
    print(f"\n{table.upper()}")

    columns = inspector.get_columns(table)

    for column in columns:
        print(f"  {column['name']} : {column['type']}")
