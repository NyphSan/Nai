"""One explicit, isolated no-clue revisit probe; never touches a production slot."""
from probe_question_clue_review import main

if __name__ == "__main__":
    main(default_mode="revisit")
