# Architecture

## Runtime view

```mermaid
flowchart TD
    U["API consumer"] --> I["CCE ingress / load balancer"]
    I --> C["Catalog service"]
    I --> O["Orders service"]
    O --> C
    C --> CD[("Catalog PostgreSQL")]
    O --> OD[("Orders PostgreSQL")]
    C --> M["AOM / Prometheus"]
    O --> M
```

## Delivery view

```mermaid
flowchart TD
    G["GitHub source"] --> Q["Quality and security gates"]
    Q --> B["CodeArts or GitHub build"]
    B --> S["Private SWR repositories"]
    S --> D["CCE development"]
    D --> A{"Release approval"}
    A --> P["CCE production"]
    P --> O["AOM verification"]
    O -->|healthy| R["Release complete"]
    O -->|unhealthy| X["Atomic rollback"]
```

## Design decisions

- GitHub is the public, reviewable source-of-truth.
- CodeArts is the Huawei-native production release option.
- Docker images are immutable and stored privately in SWR.
- Helm provides repeatable environment-specific releases.
- Database credentials are referenced from an existing Kubernetes Secret.
- Workloads run as a non-root user with a read-only root filesystem.
- NetworkPolicy limits inbound and outbound workload traffic.
- Inventory is reserved with one conditional `UPDATE products SET stock = stock - n
  WHERE id = ? AND stock >= n`, so concurrent catalog replicas cannot oversell.
- An order is written only after a successful reservation. If the write fails, or a
  concurrent request with the same `X-Idempotency-Key` stored its order first, orders
  calls `POST /api/v1/products/reservations/{reservation_id}/release` to hand the units
  back; a duplicate key returns the stored order (200) rather than a 500. Each reservation
  is recorded with its decrement in one transaction and can be released at most once, so
  a retried compensation cannot double-credit stock and no caller can add stock without a
  reservation. Once the order is stored, orders calls
  `POST /api/v1/products/reservations/{reservation_id}/commit`; a committed reservation
  answers a later release with 409, so units that were sold cannot be returned to stock
  and sold again. Release and commit are best effort and logged when they fail; a durable
  outbox is the next step for production.
- AOM and Prometheus-compatible metrics provide operational feedback.
- Orders-to-catalog calls enforce a finite timeout in the `(0, 60]` second range so invalid
  configuration cannot disable the dependency boundary or create excessive request stalls.

## Environment separation

| Environment | Namespace | Deployment | Purpose |
|---|---|---|---|
| Development | `commerce-dev` | automatic | fast integration feedback |
| Staging | `commerce-staging` | automatic after gates | production-like validation |
| Production | `commerce-prod` | protected approval | controlled release |

