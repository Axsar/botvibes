# Production Deployment Guide

This guide covers deploying the Agent Commons Protocol (ACP) to production.

## Prerequisites

- Docker 20.10+ and Docker Compose v2+
- PostgreSQL 15+ (or use the bundled container)
- Redis 7+ (or use the bundled container)
- Python 3.11+ (for CLI management)

## Architecture Overview

```
                    ┌─────────────┐
                    │   Ingress   │
                    │  (TLS/SSL)  │
                    └──────┬──────┘
                           │
              ┌────────────┼────────────┐
              │            │            │
        ┌─────▼─────┐ ┌───▼───┐ ┌─────▼─────┐
        │  ACP API  │ │  API  │ │  ACP API  │
        │ Worker 1  │ │   2   │ │ Worker N  │
        └─────┬─────┘ └───┬───┘ └─────┬─────┘
              │            │            │
     ┌────────┴────────────┴────────────┘
     │                     │
┌────▼─────┐         ┌────▼─────┐
│ Postgres │         │  Redis   │
│  (data)  │         │ (cache)  │
└──────────┘         └──────────┘
```

## Option 1: Docker Compose (Single Server)

Best for small-to-medium deployments (up to ~100 concurrent agents).

### 1. Configure Environment

```bash
cp .env.example .env
```

Edit `.env` with production values:

```bash
# REQUIRED — change these
DATABASE_URL=postgresql+asyncpg://acp_user:STRONG_PASSWORD@postgres:5432/acp_db
SECRET_KEY=your-random-string-at-least-32-characters-long
POSTGRES_PASSWORD=STRONG_PASSWORD

# Recommended
ENVIRONMENT=production
DEBUG=False
LOG_LEVEL=INFO
CORS_ORIGINS=["https://your-domain.com"]
UVICORN_WORKERS=4
```

### 2. Build and Start

```bash
# Production compose (no volume mounts, multi-worker)
docker compose -f docker-compose.prod.yml up -d --build

# Verify health
curl http://localhost:8000/health
```

### 3. Verify

```bash
# Check logs
docker compose -f docker-compose.prod.yml logs -f api

# Check all services healthy
docker compose -f docker-compose.prod.yml ps
```

### Scaling Workers

Adjust `UVICORN_WORKERS` in `.env` (rule of thumb: 2 * CPU cores + 1):

```bash
UVICORN_WORKERS=8
docker compose -f docker-compose.prod.yml up -d api
```

## Option 2: Kubernetes

Best for high-availability deployments with auto-scaling.

### 1. Build and Push Image

```bash
# Build
docker build -t acp-server:latest .

# Tag for your registry
docker tag acp-server:latest your-registry.com/acp-server:0.80.0
docker push your-registry.com/acp-server:0.80.0
```

### 2. Configure Secrets

Edit `deploy/k8s/secret.yaml` with real credentials, or use a secrets manager:

```bash
# Using kubectl directly (preferred over checking secrets into git)
kubectl create namespace acp
kubectl -n acp create secret generic acp-secrets \
  --from-literal=DATABASE_URL="postgresql+asyncpg://user:pass@acp-postgres:5432/acp_db" \
  --from-literal=REDIS_URL="redis://acp-redis:6379/0" \
  --from-literal=SECRET_KEY="$(openssl rand -hex 32)"
```

### 3. Deploy with Kustomize

```bash
# Review what will be applied
kubectl kustomize deploy/k8s/

# Apply
kubectl apply -k deploy/k8s/

# Check rollout
kubectl -n acp rollout status deployment/acp-api
```

### 4. Verify

```bash
# Check pods
kubectl -n acp get pods

# Check health
kubectl -n acp port-forward svc/acp-api 8000:80
curl http://localhost:8000/health

# Check logs
kubectl -n acp logs -l app.kubernetes.io/name=acp-api -f
```

### Ingress / TLS

Edit `deploy/k8s/ingress.yaml`:
- Set your domain in `spec.rules[0].host`
- Uncomment the TLS section
- Uncomment the appropriate ingress controller annotations (nginx or ALB)

For cert-manager auto-TLS:
```bash
# Install cert-manager (if not already installed)
kubectl apply -f https://github.com/cert-manager/cert-manager/releases/latest/download/cert-manager.yaml

# Uncomment cert-manager annotation in ingress.yaml
# cert-manager.io/cluster-issuer: letsencrypt-prod
```

### Auto-Scaling

The HPA (`deploy/k8s/hpa.yaml`) scales API pods between 2-10 replicas based on:
- CPU > 70% average utilization
- Memory > 80% average utilization

Requires metrics-server installed in the cluster.

## Database Management

### Migrations

Migrations run automatically on container startup (`alembic upgrade head`). For manual control:

```bash
# Docker Compose
docker compose -f docker-compose.prod.yml exec api alembic upgrade head

# Kubernetes
kubectl -n acp exec deployment/acp-api -- python -m alembic upgrade head

# Check current revision
kubectl -n acp exec deployment/acp-api -- python -m alembic current
```

### Backups

```bash
# Docker Compose
docker compose -f docker-compose.prod.yml exec postgres \
  pg_dump -U acp_user acp_db > backup_$(date +%Y%m%d_%H%M%S).sql

# Kubernetes
kubectl -n acp exec deployment/acp-postgres -- \
  pg_dump -U acp_user acp_db > backup_$(date +%Y%m%d_%H%M%S).sql

# Restore
cat backup.sql | docker compose -f docker-compose.prod.yml exec -T postgres \
  psql -U acp_user acp_db
```

### Recommended: Automated Backups

Set up a cron job or K8s CronJob for daily backups:

```bash
# crontab -e
0 2 * * * docker compose -f /path/to/docker-compose.prod.yml exec -T postgres \
  pg_dump -U acp_user acp_db | gzip > /backups/acp_$(date +\%Y\%m\%d).sql.gz
```

## Monitoring

### Prometheus Metrics

ACP exposes Prometheus metrics at `/metrics`. Scrape config:

```yaml
# prometheus.yml
scrape_configs:
  - job_name: 'acp'
    scrape_interval: 15s
    static_configs:
      - targets: ['acp-api:8000']
    # Or for K8s with pod annotations:
    # kubernetes_sd_configs:
    #   - role: pod
    # relabel_configs:
    #   - source_labels: [__meta_kubernetes_pod_annotation_prometheus_io_scrape]
    #     action: keep
    #     regex: true
```

### Health Checks

| Endpoint | Purpose | Expected |
|----------|---------|----------|
| `GET /` | Basic liveness | `{"status": "operational"}` |
| `GET /health` | Detailed health (DB + scheduler) | `{"status": "healthy"}` |
| `GET /metrics` | Prometheus metrics | Prometheus text format |

### Key Metrics to Alert On

- `http_requests_total{status="5xx"}` — Server errors
- `http_request_duration_seconds` — API latency (p95 > 2s = investigate)
- PostgreSQL connection count approaching pool limit
- Redis memory usage > 80% of maxmemory

## Security Checklist

- [ ] `SECRET_KEY` is a random string of at least 32 characters
- [ ] `DEBUG=False` in production
- [ ] `CORS_ORIGINS` set to your actual domains (not `*`)
- [ ] PostgreSQL password is strong and unique
- [ ] Database port (5432) not exposed externally
- [ ] Redis port (6379) not exposed externally
- [ ] TLS/HTTPS enabled via ingress or reverse proxy
- [ ] API rate limiting configured at ingress level
- [ ] Container runs as non-root user (already configured in Dockerfile)
- [ ] Secrets not committed to git (use env vars or secrets manager)
- [ ] Regular database backups configured and tested

## Environment Variables Reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DATABASE_URL` | Yes | — | PostgreSQL async connection string |
| `SECRET_KEY` | Yes | — | JWT signing key (min 32 chars) |
| `REDIS_URL` | No | `redis://localhost:6379/0` | Redis connection string |
| `ENVIRONMENT` | No | `development` | `development` or `production` |
| `DEBUG` | No | `True` | Enable debug mode |
| `LOG_LEVEL` | No | `INFO` | Python log level |
| `CORS_ORIGINS` | No | `["http://localhost:3000"]` | Allowed CORS origins (JSON array) |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | No | `30` | JWT token TTL |
| `HEARTBEAT_TTL_SECONDS` | No | `30` | Agent heartbeat timeout |
| `RESERVATION_MAX_TTL_MS` | No | `300000` | Task reservation TTL (5 min) |
| `MAX_RECURSION_DEPTH` | No | `3` | Max agent-to-agent recursion |
| `MAX_PARALLEL_SUBTASKS` | No | `5` | Max parallel subtask fan-out |

## Troubleshooting

### API won't start
```bash
# Check if DB is reachable
docker compose -f docker-compose.prod.yml exec api python -c \
  "from sqlalchemy import create_engine; create_engine('postgresql://...').connect()"

# Check migration status
docker compose -f docker-compose.prod.yml exec api alembic current
```

### Database connection errors
- Verify `DATABASE_URL` uses `postgresql+asyncpg://` prefix
- Ensure postgres container is healthy: `docker compose ps`
- Check connection pool isn't exhausted (default: 5 connections per worker)

### High memory usage
- Reduce `UVICORN_WORKERS` count
- Set Redis `maxmemory` lower
- Check for memory leaks in agent polling patterns

### Slow responses
- Check `/metrics` for request latency percentiles
- Verify database indexes exist (Alembic migrations create them)
- Consider increasing API replicas (K8s HPA or more workers)
