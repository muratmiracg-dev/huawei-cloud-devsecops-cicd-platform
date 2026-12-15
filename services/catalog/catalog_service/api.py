from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from catalog_service import repository
from catalog_service.database import get_db
from catalog_service.schemas import (
    InventoryReservation,
    ProductCreate,
    ProductRead,
    ReservationResult,
)

router = APIRouter(prefix="/api/v1/products", tags=["products"])
Database = Annotated[Session, Depends(get_db)]


@router.get("", response_model=list[ProductRead])
def products(
    database: Database,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ProductRead]:
    return repository.list_products(database, limit=limit, offset=offset)


@router.get("/{product_id}", response_model=ProductRead)
def product(product_id: int, database: Database) -> ProductRead:
    try:
        return repository.get_product(database, product_id)
    except repository.ProductNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("", response_model=ProductRead, status_code=status.HTTP_201_CREATED)
def add_product(payload: ProductCreate, database: Database) -> ProductRead:
    try:
        return repository.create_product(database, payload)
    except repository.DuplicateSkuError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{product_id}/reserve", response_model=ReservationResult)
def reserve(
    product_id: int,
    payload: InventoryReservation,
    database: Database,
) -> ReservationResult:
    try:
        product_record, reservation = repository.reserve_inventory(
            database, product_id, payload.quantity
        )
    except repository.ProductNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except repository.InsufficientStockError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return ReservationResult(
        reservation_id=reservation.id,
        product_id=product_record.id,
        sku=product_record.sku,
        quantity=payload.quantity,
        unit_price=product_record.price,
        remaining_stock=product_record.stock,
    )


@router.post("/reservations/{reservation_id}/release", response_model=ProductRead)
def release(reservation_id: UUID, database: Database) -> ProductRead:
    """Return the units of a reservation that did not become an order (idempotent)."""
    try:
        return repository.release_reservation(database, str(reservation_id))
    except repository.ReservationNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except repository.ReservationStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post(
    "/reservations/{reservation_id}/commit",
    status_code=status.HTTP_204_NO_CONTENT,
)
def commit(reservation_id: UUID, database: Database) -> Response:
    """Mark a reservation as consumed by a confirmed order so it can no longer be released."""
    try:
        repository.commit_reservation(database, str(reservation_id))
    except repository.ReservationNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except repository.ReservationStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
