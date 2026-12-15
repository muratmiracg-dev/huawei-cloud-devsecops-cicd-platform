import logging
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from orders_service import repository
from orders_service.catalog_client import CatalogClient, CatalogDependency, CatalogServiceError
from orders_service.database import get_db
from orders_service.metrics import ORDER_COUNT
from orders_service.schemas import OrderCreate, OrderRead, ReservationResult

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/orders", tags=["orders"])
Database = Annotated[Session, Depends(get_db)]


@router.get("", response_model=list[OrderRead])
def orders(
    database: Database,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[OrderRead]:
    # Bounded like the catalog listing: the order table only grows, and returning it
    # whole made every list call slower and an easy way to exhaust memory.
    return repository.list_orders(database, limit=limit, offset=offset)


@router.get("/{order_id}", response_model=OrderRead)
def order(order_id: str, database: Database) -> OrderRead:
    order_record = repository.get_order(database, order_id)
    if order_record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    return order_record


@router.post("", response_model=OrderRead, status_code=status.HTTP_201_CREATED)
async def add_order(
    payload: OrderCreate,
    response: Response,
    database: Database,
    catalog: CatalogDependency,
    idempotency_key: Annotated[
        str | None,
        Header(alias="X-Idempotency-Key", min_length=8, max_length=128),
    ] = None,
) -> OrderRead:
    if idempotency_key is not None:
        idempotency_key = idempotency_key.strip()
        if len(idempotency_key) < 8:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Idempotency key must contain at least 8 non-whitespace characters",
            )
    request_key = idempotency_key or str(uuid4())
    existing = repository.get_by_idempotency_key(database, request_key)
    if existing is not None:
        if existing.product_id != payload.product_id or existing.quantity != payload.quantity:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency key has already been used with a different order payload",
            )
        response.status_code = status.HTTP_200_OK
        return existing

    try:
        reservation = await catalog.reserve(payload.product_id, payload.quantity)
    except CatalogServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    try:
        created = repository.create_order(
            database,
            idempotency_key=request_key,
            product_id=payload.product_id,
            quantity=payload.quantity,
            unit_price=reservation.unit_price,
        )
    except IntegrityError:
        # A concurrent request with the same idempotency key stored its order first.
        # Hand back the reserved units and answer as an idempotent replay instead of
        # failing with 500 and leaving the stock reserved twice.
        database.rollback()
        await _release_quietly(catalog, reservation)
        existing = repository.get_by_idempotency_key(database, request_key)
        if existing is None:
            raise
        if existing.product_id != payload.product_id or existing.quantity != payload.quantity:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency key has already been used with a different order payload",
            ) from None
        response.status_code = status.HTTP_200_OK
        return existing
    except Exception:
        database.rollback()
        await _release_quietly(catalog, reservation)
        raise
    ORDER_COUNT.inc()
    await _commit_quietly(catalog, reservation)
    return created


async def _commit_quietly(catalog: CatalogClient, reservation: ReservationResult) -> None:
    """Mark the reservation as sold so a later release cannot return its units to stock.

    The order is already stored, so a failed commit is logged rather than failing the
    request; the reservation then stays releasable only by this service.
    """
    try:
        await catalog.commit(reservation.reservation_id)
    except CatalogServiceError:
        logger.warning(
            "Could not commit the catalog reservation of a confirmed order",
            extra={"reservation_id": str(reservation.reservation_id)},
        )


async def _release_quietly(catalog: CatalogClient, reservation: ReservationResult) -> None:
    """Best-effort compensation; a failed release must not hide the original error.

    Releases the catalog-issued reservation id, so neither the compensation call nor
    the log line is built from raw request input, and a retried release cannot return
    the same units twice.
    """
    try:
        await catalog.release(reservation.reservation_id)
    except CatalogServiceError:
        logger.warning(
            "Could not release a catalog reservation after a failed order write",
            extra={"reservation_id": str(reservation.reservation_id)},
        )
