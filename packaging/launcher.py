"""Point d'entrée de l'application empaquetée (PyInstaller) : lance l'interface."""

import sys

from octophage.gui import main

if __name__ == "__main__":
    sys.exit(main())
