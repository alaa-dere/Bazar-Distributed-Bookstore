# Bazar.com – Distributed Bookstore

A multi-tier online bookstore developed for the Distributed and Operating Systems course.

## Project Overview

Bazar.com is a small online bookstore that contains seven books.

The system uses a two-tier architecture with three microservices. In Lab 2
the catalog and order services run as two replicas each, so five containers
run in total:

- **Frontend Service:** Receives client requests, caches book information in memory, and sends the other requests to the replicas in turn (round-robin).
- **Catalog Service** (`catalog1`, `catalog2`): Manages book information, including titles, topics, prices, and available quantities. `catalog1` is the primary and applies every write. `catalog2` is the backup.
- **Order Service** (`order1`, `order2`): Processes book purchases and maintains an order history. Each replica copies its orders to the other one.

The microservices communicate using HTTP REST APIs and exchange data in JSON format.

| Lab 2 document | Content |
|---|---|
| [docs/lab2_design_document.pdf](docs/lab2_design_document.pdf) | Design, tradeoffs, improvements and performance results |
| [docs/lab2_sample_output.txt](docs/lab2_sample_output.txt) | Output of a full run |
| [docs/lab2_replication_output.txt](docs/lab2_replication_output.txt) | Output of the replication and recovery test |
| [docs/performance/7d3a9c21/report.md](docs/performance/7d3a9c21/report.md) | Full performance measurements |

## Technology Stack

- Python 3.11
- Flask 3.1.3
- SQLite
- Docker and Docker Compose
- Requests 2.34.2
- pytest 9.2.0
- Git and GitHub

## Project Structure

```text
Bazar-Distributed-Bookstore/
├── frontend/
│   ├── app.py
│   ├── cache.py
│   ├── cache_routes.py
│   ├── catalog_routes.py
│   ├── load_balancer.py
│   ├── order_routes.py
│   └── Dockerfile
├── catalog/
│   ├── app.py
│   ├── db.py
│   └── Dockerfile
├── order/
│   ├── app.py
│   ├── db.py
│   └── Dockerfile
├── client/
│   └── client.py
├── scripts/
│   ├── benchmark_cache.py
│   ├── sample_output.py
│   ├── smoke_replication.py
│   ├── benchmark.compose.yml
│   ├── cache-off.compose.yml
│   └── cache-on.compose.yml
├── tests/
├── shared/
│   ├── API_CONTRACT.md
│   ├── LAB2_FRONTEND_CONTRACT.md
│   └── LAB2_REPLICATION_CONTRACT.md
├── docs/
├── docker-compose.yml
├── requirements.txt
├── .dockerignore
├── .gitignore
└── README.md
```

## Prerequisites

The following software is required:

- Git
- Docker Desktop with Linux containers and Docker Compose

The services run inside Docker, so Python is not needed for them.
Python 3.11 is only needed on the host to run the client and the tests.

## Getting Started

### 1. Clone the Repository

```bash
git clone https://github.com/alaa-dere/Bazar-Distributed-Bookstore.git
cd Bazar-Distributed-Bookstore
```

### 2. Build and Start the Services

Make sure Docker Desktop is running.

Run:

```bash
docker compose up --build -d --remove-orphans
```

`--remove-orphans` removes containers left over from Lab 1, which would
otherwise keep using the same ports.

### 3. Check Service Status

```bash
docker compose ps
```

All five services should eventually report a healthy status.

### 4. Check the Health Endpoints

| Service | URL |
|---|---|
| Frontend | http://localhost:5000/health |
| catalog1 | http://localhost:5001/health |
| catalog2 | http://localhost:5011/health |
| order1 | http://localhost:5002/health |
| order2 | http://localhost:5012/health |

Each endpoint returns a JSON response containing the service name and its running status.

## REST API

The full API contract is in [shared/API_CONTRACT.md](shared/API_CONTRACT.md).
The Lab 2 additions are in [LAB2_FRONTEND_CONTRACT.md](shared/LAB2_FRONTEND_CONTRACT.md)
and [LAB2_REPLICATION_CONTRACT.md](shared/LAB2_REPLICATION_CONTRACT.md).

| Service | Method | Endpoint | Description |
|---|---|---|---|
| Frontend | GET | `/search/<topic>` | Forwards to the catalog search |
| Frontend | GET | `/info/<id>` | Answers from the cache, or forwards to the catalog info |
| Frontend | POST | `/purchase/<id>` | Forwards to the order service |
| Frontend | POST | `/cache/invalidate/<id>` | Remove a book from the cache (used by the catalog) |
| Frontend | GET | `/cache/stats` | Number of cache hits, misses and invalidations |
| Catalog | GET | `/search/<topic>` | Books with this topic |
| Catalog | GET | `/info/<id>` | Title, quantity and price of a book |
| Catalog | PUT | `/update/<id>` | Change the price or the stock |
| Catalog | POST | `/decrement/<id>` | Take one copy from the stock |
| Catalog | PUT | `/internal/replicate/<id>` | Receive a row from the primary (backup only) |
| Catalog | GET | `/internal/snapshot` | All books with their versions |
| Order | POST | `/purchase/<id>` | Buy one copy of a book |
| Order | POST | `/internal/orders` | Receive orders from the other replica |
| Order | GET | `/internal/orders` | All orders on this replica |

### Purchase

```bash
curl -X POST http://localhost:5000/purchase/2
```

Success (HTTP 200):

```json
{
  "message": "bought book RPCs for Noobs",
  "book_id": 2,
  "title": "RPCs for Noobs",
  "status": "success"
}
```

How a purchase works:

1. The frontend forwards the request to the next order replica.
2. The order service calls `GET /info/<id>` on its catalog replica to check
   that the book exists and is in stock.
3. The order service calls `POST /decrement/<id>` on the catalog. If the
   request reaches `catalog2`, it is forwarded to `catalog1`.
4. `catalog1` locks the book, invalidates the frontend cache, takes one copy,
   updates `catalog2`, and invalidates the cache again. Two buyers can never
   both get the last copy.
5. The order is saved in `orders.db`, the order service prints
   `bought book <title>`, and the order is copied to the other replica.
6. If the order cannot be saved, the order service gives the copy back
   with `PUT /update/<id>` and `{"quantity_delta": 1}`.

Error responses:

| Status | Meaning |
|---|---|
| 404 | Book not found |
| 409 | Book out of stock |
| 500 | Order could not be saved (the copy is given back) |
| 503 | Order or catalog service unavailable |
| 504 | Order service timed out |

## Running the Client

The client is a small command line program in `client/client.py`. It runs
on the host and sends requests to the frontend at `http://localhost:5000`.

Install the requirements once:

```bash
pip install -r requirements.txt
```

Start the services as described above, then run:

```bash
python client/client.py search "distributed systems"
python client/client.py search "undergraduate school"
python client/client.py info 5
python client/client.py purchase 5
```

To use a different frontend address, set `FRONTEND_URL`:

```bash
FRONTEND_URL=http://192.168.1.10:5000 python client/client.py info 2
```

On Windows (cmd):

```bat
set FRONTEND_URL=http://192.168.1.10:5000
python client\client.py info 2
```

The Lab 2 output is saved in `docs/lab2_sample_output.txt`. The Lab 1 output
is still in `docs/sample_output.txt`. To record the Lab 2 output again, run
this while the services are running:

```bash
python scripts/sample_output.py
```

## Cache Settings

The cache is on by default. To run the system with the cache off:

```bash
docker compose -f docker-compose.yml -f scripts/cache-off.compose.yml up -d
```

Run `docker compose up -d` to turn it on again.

## Running the Tests

The tests use Flask test clients and temporary SQLite databases, so
Docker does not need to be running.

```bash
pip install -r requirements.txt
python -m pytest -v tests
```

| File | What it tests |
|---|---|
| `tests/test_catalog.py` | Catalog search, info, update, decrement and concurrent decrements |
| `tests/test_frontend.py` | Frontend forwarding to the catalog |
| `tests/test_cache.py` | Cache hits, misses, cache off, concurrent requests |
| `tests/test_cache_invalidation.py` | The invalidation endpoint |
| `tests/test_load_balancer.py` | Round-robin over the replicas |
| `tests/test_replication.py` | Replicas stay in sync, cache consistency, concurrent buyers, failures and recovery |
| `tests/test_benchmark_cache.py` | The benchmark script |
| `tests/test_order.py` | Purchase success, 404, 409, catalog down or timeout, stock restore, and two buyers racing for the last copy |

With the services running in Docker, this test also stops and restarts
`catalog2` and checks that it catches up:

```bash
python scripts/smoke_replication.py
```

## Performance Measurements

The benchmark starts its own containers with fresh databases, once with the
cache on and once with it off, and removes them at the end:

```bash
python scripts/benchmark_cache.py --warmup 5 --rounds 3 --requests 20
```

See [docs/performance/README.md](docs/performance/README.md) for details.

## Database Setup

Every catalog and order replica has its own SQLite database:

- `catalog.db`: Stores book information.
- `orders.db`: Stores order records.

Both databases are initialized automatically when their corresponding services start.

Docker named volumes provide persistent storage:

- `catalog1_data` and `catalog2_data`
- `order1_data` and `order2_data`

The Lab 1 volumes are not used or changed.

The database files are not committed to GitHub.

## Docker Commands

Build and run the services:

```bash
docker compose up --build -d --remove-orphans
```

View logs:

```bash
docker compose logs -f
```

Check container status:

```bash
docker compose ps
```

Stop and remove the containers while preserving the database volumes:

```bash
docker compose down
```

**Warning:** Running `docker compose down -v` also removes the database volumes and deletes the stored data.

## Development Workflow

Contributors should create separate feature branches for their work.

Branch naming:

- `feature/<name>` for new code, e.g. `feature/client`
- `docs/<name>` for documentation, e.g. `docs/readme`

Changes should be committed with descriptive messages and merged into the main branch through pull requests.
