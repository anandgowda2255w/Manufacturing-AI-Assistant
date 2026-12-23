# Manufacturing AI Assistant

製造データ分析AIアシスタント

Manufacturing AI Assistant is a chatbot for the shop floor. Users ask questions in plain English, such as *"OEE of NOVA-02 on 23 June 2026"* or *"Shift wise production of HMC -2 yesterday"*, and get answers built from the factory's machine data.

The factory system is the source of truth. The numbers are calculated with the same rules as the factory system's report screens, so the chatbot and the factory's reports show the same values. The language model only understands the question and words the answer. It cannot query the database, write SQL or change any number.

## What you can ask

| Area | Example question |
| --- | --- |
| Machine status | Is NOVA-02 running now? |
| Production | Production of NOVA-02 on 13 May 2026, day-wise or shift-wise, with the part list (as in the factory's Part Count report) |
| OEE and utilisation | OEE of HMC -2 on 13 May 2026; shift wise utilization of NOVA-02; utilization of HMC -2 in May 2026 |
| Part-wise and operator-wise OEE | Part wise OEE of HMC -2 on 19 June 2026; operator wise OEE of NOVA-02 by shift |
| Work orders | Production of HMC -2 for product 100001 on 13 May 2026 |
| Downtime | Downtime of HMC -2 on 23 June 2026, with reasons and shift-wise split |
| Setup time | Setup time of HMC -2 on 13 May 2026 |
| Rejections | Rejections of NOVA-02 on 13 May 2026 |
| Alarms | Alarm history of NOVA-02 last week |
| Production orders | Progress of the open production orders |
| Comparisons, rankings and trends | Compare NOVA-02, HMC -2 and VC-9 on 13 May 2026; which machine had the lowest OEE yesterday |

Answers come with data tables and charts, and can be exported to Excel and PDF.

## How it works

1. **Understanding the question.** Text patterns, with the language model as a fallback, turn the question into one registered analysis function plus its machine, dates and shift.
2. **Getting the numbers.** That function runs fixed, read-only queries against the factory PostgreSQL database and applies the factory system's calculation rules.
3. **Writing the answer.** The answer is built from those results. When the language model rewords it, every number is checked against the results, and any reply with a number that is not in the data is replaced by the fixed answer.

Users sign in with their factory account and only see the machines assigned to them in the factory system. Every request is checked, from the chat and from the REST API.

**Language models:** Groq `openai/gpt-oss-20b` is the primary model, with Ollama `llama3.2:3b` as the fallback. A deployment can use another provider by changing `.env` only: any OpenAI-compatible endpoint, or the client's own adapter function (see [Choosing a language-model provider](docs/deployment/llm-providers.md)).

![How a question becomes an answer](docs/architecture/images/ai_function_calling.png)

## Requirements

- Python 3 (tested on 3.14) and the packages in `src/requirements.txt`
- Network access to the factory PostgreSQL database, with a read-only database role (never the superuser)
- A Groq API key, and/or Ollama running locally with `llama3.2:3b`

## Setup

Run these from the repository root in PowerShell.

1. Create a virtual environment and install the packages:

   ```powershell
   python -m venv venv
   venv\Scripts\activate
   pip install -r src\requirements.txt
   ```

2. Copy the example settings and fill them in:

   ```powershell
   copy src\.env.example src\.env
   ```

   In `src\.env`, set the factory database connection, the Groq API key and models, and the plant time zone. Each setting is explained by the comments in `src\.env.example`. Never commit `.env`.

3. Start the chatbot:

   ```powershell
   cd src
   streamlit run dashboard/app.py
   ```

4. Optional: start the REST API from the `src` folder:

   ```powershell
   uvicorn main:app
   ```

## Running it for real users

- Put the chatbot and the REST API behind an HTTPS proxy. Neither encrypts traffic by itself. The page address holds a session key (`?s=`); it works only from the browser and address that signed in, but keep it out of shared logs.
- Run one server process for each. Sign-in limits and web sessions are kept in memory, so a restart signs everyone out.
- Sign-ins and machine access are saved to `audit/audit-YYYY-MM-DD.jsonl`: who, which machine, when and the outcome, never the question or a password. `MFGAI_AUDIT_DIR` changes the folder. Back it up and decide how long to keep it.
- Leave `MFGAI_ENV`, `MFGAI_AUTH_MODE` and `MFGAI_ALLOW_UNAUTHENTICATED_PIPELINE` unset.
- User passwords are checked the way the factory system stores them: encrypted with a key, not hashed. Anyone holding `MFGAI_FACTORY_PASSWORD_KEY` and the user table can read them. Only the factory system can change this.
- As in the factory system, an administrator or supervisor with no machine list sees every machine.
- Service accounts for the REST API can sign in but see no machines yet; machine access for them is not implemented.

## Project structure

| Folder | Contents |
| --- | --- |
| `src/dashboard/` | Streamlit app: chat, data tables, charts, Excel and PDF reports |
| `src/llm/` | Question understanding, function selection and answer text |
| `src/analytics/` | The analysis functions the chatbot calls |
| `src/factory_data/` | Factory calculation rules and read-only database access |
| `src/backend/` | Sign-in, machine permissions and the function registry |
| `src/main.py` | REST API (FastAPI) |
| `src/scripts/` | Parity checks against the factory system and admin tools |
| `src/tests/` | Automated tests |
| `mcp_server/` | Connects Claude and ChatGPT to the same analysis functions |
| `docs/` | Guides and diagrams |

## Tests

```powershell
cd src
python -m pytest -q -n auto
```

Tests that need a throw-away PostgreSQL test database are skipped unless one is configured. They never run against the live factory database. To run them, create a database whose name contains `test`, owned by a role that is not a superuser, and run them one at a time:

```powershell
$env:MFGAI_TEST_PG_DATABASE = "mfgai_test"
$env:MFGAI_TEST_PG_DSN = "host=127.0.0.1 dbname=mfgai_test user=mfgai_tester password=<PASSWORD>"
python -m pytest -q tests/factory_data_p2
```

They drop and recreate their own tables. Set `MFGAI_TEST_PG_ALLOW_ROLE_DDL=1` as well to include the tests that create temporary roles; the role then needs `CREATEROLE`.

## Guides

- [Choosing a language-model provider](docs/deployment/llm-providers.md): Groq, any OpenAI-compatible endpoint, your own adapter or Ollama, set in `.env`.
- [MCP server](mcp_server/README.md): ask about machine data from Claude or ChatGPT through fixed, read-only tools.
- [Database access](src/database/README.md): what the assistant reads, and the role it needs.
