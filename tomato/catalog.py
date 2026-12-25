"""Small server-owned menus. Order receipts retain the names and prices at checkout."""

from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from tomato.auth import CurrentActor, Database, Role
from tomato.errors import ErrorResponse
from tomato.evaluation import Point

router = APIRouter(tags=["Menus"], responses={s: {"model": ErrorResponse} for s in (401, 403)})


class Dish(BaseModel):
    id: str
    name: str
    price: int


class Menu(BaseModel):
    key: str
    name: str
    cuisine: str
    dishes: list[Dish]


class Restaurant(Menu):
    id: UUID


def menu(key: str, name: str, cuisine: str, *dishes: tuple[str, str, int]) -> Menu:
    return Menu(
        key=key,
        name=name,
        cuisine=cuisine,
        dishes=[Dish(id=code, name=label, price=rupees * 100) for code, label, rupees in dishes],
    )


MENUS = {
    m.key: m
    for m in (
        menu(
            "tawa",
            "Tawa House",
            "North Indian",
            ("paneer", "Paneer tikka roll", 129),
            ("dal", "Dal makhani", 169),
            ("naan", "Garlic naan", 49),
            ("lassi", "Mango lassi", 79),
        ),
        menu(
            "slice",
            "Slice Society",
            "Wood-fired pizza",
            ("margherita", "Classic margherita", 229),
            ("pesto", "Pesto & mushroom pizza", 279),
            ("garlic", "Cheesy garlic bread", 99),
            ("lemonade", "Basil lemonade", 69),
        ),
        menu(
            "idli",
            "Filter & Fold",
            "South Indian",
            ("dosa", "Masala dosa", 119),
            ("idli", "Ghee podi idli", 89),
            ("vada", "Medu vada", 69),
            ("coffee", "Filter coffee", 49),
        ),
        menu(
            "wok",
            "Red Wok",
            "Indo-Chinese",
            ("noodles", "Hakka noodles", 149),
            ("chilli", "Chilli paneer", 189),
            ("rice", "Schezwan fried rice", 159),
            ("momos", "Steamed veg momos", 109),
        ),
        menu(
            "dum",
            "Dum Diaries",
            "Biryani & kebabs",
            ("chicken", "Chicken dum biryani", 249),
            ("veg", "Vegetable biryani", 199),
            ("kebab", "Seekh kebab", 179),
            ("raita", "Boondi raita", 49),
        ),
        menu(
            "scoop",
            "Sugar Lane",
            "Desserts & shakes",
            ("brownie", "Fudge brownie", 109),
            ("sundae", "Chocolate sundae", 149),
            ("kulfi", "Pistachio kulfi", 79),
            ("shake", "Strawberry shake", 119),
        ),
    )
}


@router.get("/api/restaurants")
async def restaurants(actor: CurrentActor, db: Database) -> list[Restaurant]:
    """List only available storefronts in this customer's environment."""
    actor.require_role(Role.CUSTOMER)
    async with db.connect() as conn:
        rows = await conn.execute(
            text("""
                SELECT r.id, r.menu_key FROM actors r JOIN actors c ON c.id=:customer
                WHERE r.enabled AND r.role='restaurant' AND r.origin IS NOT NULL
                    AND NOT r.is_eval AND r.is_demo=c.is_demo AND r.menu_key=ANY(:keys)
                ORDER BY r.created_at, r.username, r.id LIMIT 10
            """),
            {"customer": actor.id, "keys": list(MENUS)},
        )
        return [Restaurant(id=r.id, **MENUS[r.menu_key].model_dump()) for r in rows]


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dish_id: str = Field(min_length=1, max_length=40)
    quantity: int = Field(strict=True, ge=1, le=20)


class MenuOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    restaurant_id: UUID
    menu_key: str = Field(min_length=1, max_length=40)
    delivery: Point
    items: list[Item] = Field(min_length=1, max_length=20)
    quoted_total: int = Field(strict=True, gt=0, le=2**53 - 1)


class Line(Dish):
    quantity: int


class Basket(BaseModel):
    restaurant: str
    items: list[Line]


def quote(data: MenuOrder) -> tuple[Basket, int]:
    shop = MENUS.get(data.menu_key)
    if not shop:
        raise HTTPException(422, "Unknown menu")
    choices = {d.id: d for d in shop.dishes}
    lines = []
    for item in data.items:
        dish = choices.pop(item.dish_id, None)
        if not dish:
            raise HTTPException(422, "Unknown or repeated dish")
        lines.append(Line(**dish.model_dump(), quantity=item.quantity))
    total = sum(line.price * line.quantity for line in lines)
    if data.quoted_total != total:
        raise HTTPException(409, "Menu prices changed. Review the latest menu")
    return Basket(restaurant=shop.name, items=lines), total
