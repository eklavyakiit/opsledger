
from database.db import Base, engine
from database import models

def init_db():
    print("Initializing database...")

    Base.metadata.create_all(bind=engine)

    print("Database initialized successfully!")
    print("Tables created:")

    for table in Base.metadata.sorted_tables:
        print(f"- {table.name}")

if __name__ == "__main__":
    init_db()
