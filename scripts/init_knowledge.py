"""Initialize the two explicitly configured, user-controlled PostgreSQL databases."""
import os
from src.knowledge.craft import CraftDatabase
from src.knowledge.screenplay import ScreenplayDatabase

def main():
    craft = os.environ.get("CRAFT_DSN")
    screenplay = os.environ.get("SCREENPLAY_DSN")
    if not craft or not screenplay:
        raise SystemExit("Set CRAFT_DSN and SCREENPLAY_DSN to your own PostgreSQL databases.")
    if craft == screenplay:
        raise SystemExit("Use separate databases for craft and screenplay knowledge.")
    CraftDatabase(craft).initialize()
    ScreenplayDatabase(screenplay).initialize()
    print("Knowledge schemas initialized. No reference documents have been imported.")

if __name__ == "__main__":
    main()
