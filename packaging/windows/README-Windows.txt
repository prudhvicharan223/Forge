FORGE - AUTONOMOUS AI CODING AGENT
Windows quick start
===============================================================================

Forge is a coding agent that reads your project, writes code, runs checks,
and repairs failures. It runs in your browser and in a terminal.

WHAT IS IN THIS DOWNLOAD
------------------------------------------------------------------------------
Forge-Windows.exe         Single-file app. Python is inside the file.
Forge-Windows.zip         The same exe, the .env template, and this readme.
Forge-Windows-Portable.zip
                          Source files and Start-Forge.bat. Needs Python 3.9+
                          installed on Windows.

No API key is included. Keys are never stored in the app.

START THE WORKSPACE
------------------------------------------------------------------------------
1. Put Forge.exe in your project folder.
   Or open a terminal in your project folder and run:
       C:\path\to\Forge.exe --cwd C:\path\to\your-project

2. Double-click Forge.exe.
   A console window opens. Forge starts a local server and opens the workspace
   in your default browser:
       http://127.0.0.1:8765
   Keep the console window open while you use Forge. Close it to stop Forge.

   The server listens on 127.0.0.1 only. Other machines cannot connect.

3. Pick a provider and model at the top of the page, then type a task.
   The agent reads files, edits code, asks before commands, runs tests, and
   prints a report when done.

ADD A MODEL
------------------------------------------------------------------------------
Use one of these options. Forge reads real environment variables first, then a
.env file in the project folder, then a .env file next to Forge.exe.

  Cloud providers (copy .env.example to .env next to Forge.exe and fill in):
      ANTHROPIC_API_KEY=your-key-here
      OPENAI_API_KEY=your-key-here
      GEMINI_API_KEY=your-key-here

  Local models with Ollama (no key needed):
      1. Install Ollama from https://ollama.com/download
      2. Run:  ollama pull qwen2.5-coder:7b
      3. Keep Ollama running. Forge uses http://localhost:11434 by default.

With "auto" provider, Forge uses the first cloud key it finds, in this order:
Anthropic, OpenAI, Gemini. If no cloud key is set, it uses Ollama.

Never commit .env. It is ignored by git.

COMMAND LINE
------------------------------------------------------------------------------
  Forge.exe --version
  Forge.exe --help
  Forge.exe "Build a todo CLI in Python with tests and run the tests"
  Forge.exe --provider ollama "Add input validation and tests"
  Forge.exe --mode team "Refactor the parser and add tests"
  Forge.exe --cwd C:\dev\my-app --serve --open
  Forge.exe --yolo "Fix the failing tests"     (destructive commands still ask)

Python tests in your project are run with the Python installed on Windows
(python or py -3). The exe has its own Python, but it does not include pip.
For Python test runs or pip installs, install Python 3.9+ from
https://www.python.org/downloads/ and tick "Add python.exe to PATH".

PORTABLE ZIP (needs Python)
------------------------------------------------------------------------------
Extract Forge-Windows-Portable.zip, open the folder, and run Start-Forge.bat.
It starts the workspace with your installed Python and opens the browser.
Or run:  python agent.py --serve --open

WINDOWS NOTES
------------------------------------------------------------------------------
- Windows SmartScreen may warn because Forge.exe is not code-signed. Choose
  "More info" and "Run anyway" if you trust the download from the official
  Releases page.
- If port 8765 is in use, start with another port:
      Forge.exe --serve --open --port 8790
- Forge.exe is built from this repository by GitHub Actions on every release.
  Check SHA256SUMS.txt in the release assets to verify your download.
- Forge lives at: https://github.com/prudhvicharan223/Android-application-

SAFETY
------------------------------------------------------------------------------
- All file paths must stay inside the project folder.
- Commands, deletes, moves, installs, and commits ask for approval unless
  auto-approve is on. Deletes and destructive commands always ask.
- Originals of changed files are backed up to .agent\backups in the project.
- API keys stay on the server. They are never sent to the browser page.
