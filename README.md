# PI-231 Queue Bot

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![aiogram](https://img.shields.io/badge/aiogram-3.x-blue)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Database-4169E1?logo=postgresql&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)
![Users](https://img.shields.io/badge/Active%20users-30-brightgreen)
![GitHub stars](https://img.shields.io/github/stars/mievvchuk/pi231-queue-bot)

An open-source Telegram bot for academic queue management,
class schedules, polls, and student coordination.

## About

PI-231 Queue Bot was developed to solve a real problem faced
by college students in Ukraine: organizing queues for
laboratory and practical assessments.

Instead of managing queues manually, students can join
electronic queues, track their positions, exchange places,
and manage their academic activities directly in Telegram.

The project is actively maintained and improved based on
feedback from its users.

## Real-world impact

- 30 active student users.
- Used in a real educational environment in Ukraine.
- Reduces confusion during laboratory assessments.
- Simplifies queue management and student coordination.
- Helps students organize their academic activities.

The long-term goal is to make the system easily reusable
by other student groups and educational institutions.

## Features

### Queue management

- Create and manage electronic queues.
- Join and leave queues.
- Track current queue positions.
- Exchange positions with other students.
- Specify the number of laboratory assignments.
- Mark assignments as completed.
- Transfer students between queue sessions.
- View archived queues.

### Academic schedule

- Daily and weekly class schedules.
- Numerator and denominator week support.
- Schedule editing.
- Class replacement management.
- Working Saturday configuration.
- Scheduled notifications.
- AI-assisted recognition of schedule replacements
  from images with manual confirmation.

### Polls

- Create and publish Telegram polls.
- Anonymous and multiple-choice voting.
- Poll timers.
- Live results and voting statistics.
- Poll history.

### Administration

- Role-based access control.
- Student and administrator management.
- Subject and teacher management.
- Queue administration.
- User blocking.
- Administrative activity logging.
- Maintenance tools.

### Analytics

- Queue statistics.
- Subject reports.
- Student activity statistics.
- Visual charts.
- CSV data export.

## Technology stack

| Technology | Purpose |
|---|---|
| Python 3.11+ | Core application |
| aiogram 3 | Telegram Bot API |
| PostgreSQL | Application database |
| SQLite | Local database and testing |
| psycopg | PostgreSQL integration |
| aiohttp | Asynchronous HTTP and health checks |
| Pillow | Chart generation |
| pytest | Automated testing |
| FSM | Conversation state management |

## Project structure

```text
pi231-queue-bot/
├── bot.py
├── config.py
├── db.py
├── subjects.py
├── subjects.json
├── schedule.json
├── handlers/
│   ├── admin.py
│   ├── student.py
│   ├── schedule.py
│   ├── polls.py
│   ├── start.py
│   └── common.py
├── services/
├── tests/
├── requirements.txt
├── .env.example
├── LICENSE
└── README.md
```

The application separates Telegram handlers, business logic,
database operations, and automated tests.

## Getting started

### Requirements

- Python 3.11 or newer
- Git
- PostgreSQL database
- Telegram bot token from @BotFather

### Installation

Clone the repository:

```bash
git clone https://github.com/mievvchuk/pi231-queue-bot.git
cd pi231-queue-bot
```

Create a virtual environment:

```bash
python -m venv .venv
```

Activate it on Windows:

```powershell
.\.venv\Scripts\Activate.ps1
```

Or on Linux and macOS:

```bash
source .venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

### Configuration

Create a `.env` file based on `.env.example`.

```dotenv
BOT_TOKEN=your_telegram_bot_token
OWNER_ID=your_telegram_id
INITIAL_ADMIN_IDS=your_telegram_id
DATABASE_URL=postgresql://user:password@host/database
STUDENT_GROUP=PI-231
TZ=Europe/Kyiv
NOTIFICATION_TIME=17:00
```

### Environment variables

| Variable | Description |
|---|---|
| BOT_TOKEN | Telegram bot token |
| OWNER_ID | Bot owner's Telegram ID |
| INITIAL_ADMIN_IDS | Initial administrator IDs |
| DATABASE_URL | Database connection URL |
| STUDENT_GROUP | Student group name |
| TZ | Application timezone |
| NOTIFICATION_TIME | Scheduled notification time |
| SUBJECTS_PATH | Subjects configuration file |
| SCHEDULE_PATH | Schedule configuration file |
| PORT | HTTP health check port |
| RECOGNITION_API_KEY | Optional AI recognition API key |

The AI recognition feature requires a configured API key.
Core queue management does not depend on an AI provider.

Never commit your `.env` file or API credentials.

### Running the bot

```bash
python bot.py
```

Open the bot in Telegram and send `/start`.

## Telegram commands

| Command | Description |
|---|---|
| /start | Start the bot |
| /today | Today's schedule |
| /tomorrow | Tomorrow's schedule |
| /week | Weekly schedule |
| /schedule | Base class schedule |
| /replacements | Class replacements |
| /subgroup | Change student subgroup |
| /status | Bot status |

## Testing

Run the automated test suite:

```bash
python -m pytest
```

The tests cover:

- Queue management.
- Student operations.
- Administrator permissions.
- Class schedules.
- Polls and statistics.
- User management.
- Database operations.
- Schedule replacement recognition.
- Regression scenarios.

Tests use a temporary SQLite database.

## Reliability and security

The project implements:

- Role-based authorization.
- Database transactions.
- Unique queue constraints.
- Protection against duplicate queue entries.
- Database migrations.
- Administrative activity logging.
- Environment-based credential configuration.
- Automatic polling reconnection.
- HTTP health check endpoints.

## Current limitations

- The system was originally designed for a single student group.
- Some configuration is specific to the original group.
- Unfinished conversational states may be lost after a restart.
- AI-assisted image recognition requires an external API.

## Roadmap

- Improve configuration for different student groups.
- Simplify deployment.
- Expand automated test coverage.
- Improve documentation.
- Improve accessibility and localization.
- Optimize performance and database operations.
- Strengthen security and reliability.

## Contributing

Contributions, bug reports, and feature suggestions are welcome.

1. Fork the repository.
2. Create a feature branch.
3. Implement your changes.
4. Run the automated tests.
5. Submit a pull request.

You can also report issues through GitHub Issues.

## License

This project is licensed under the MIT License.

See [LICENSE](LICENSE) for details.

## Author

**Mykhailo Yevchuk**

Software Engineering Student, Ukraine.

GitHub: [@mievvchuk](https://github.com/mievvchuk)
