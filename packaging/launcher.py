"""Point d'entrée de l'application empaquetée (PyInstaller).

Sans argument : l'interface. « OctoPhage mcp » : le serveur MCP pour Claude Desktop,
qui lance l'exécutable de l'app avec cet argument.
"""

import sys

if __name__ == "__main__":
    if sys.argv[1:2] == ["mcp"]:
        from octophage.cli import main as cli_main
        sys.exit(cli_main(sys.argv[1:]))
    from octophage.gui import main
    sys.exit(main())
