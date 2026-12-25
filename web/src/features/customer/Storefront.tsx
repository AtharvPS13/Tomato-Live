import { useEffect, useState } from 'react'
import { ArrowRight, ListOrdered, Minus, Plus, Store } from 'lucide-react'
import { failure, type Client, type Schema } from '../../api/client'
import { Busy, Notice, money } from '../../shared/ui'
import { DishArt } from './DishArt'

type Shop = Schema['Restaurant']
export function Storefront({
  client,
  browse,
  history,
  manual,
  message,
}: {
  client: Client
  browse: (shop: Shop) => void
  history: () => void
  manual: () => void
  message: string
}) {
  const [menus, setMenus] = useState<Shop[]>()
  const [error, show] = useState('')
  const [retry, reload] = useState(0)
  useEffect(() => {
    const c = new AbortController()
    client
      .restaurants(c.signal)
      .then((list) => {
        if (!c.signal.aborted) setMenus(list)
      })
      .catch((e) => {
        if (!c.signal.aborted) show(failure(e))
      })
    return () => c.abort()
  }, [client, retry])
  return (
    <main className="market stack" id="main">
      <div className="row section-title">
        <div>
          <span className="kicker">
            <Store />
            Restaurants
          </span>
          <h1>What are you craving?</h1>
        </div>
        <button className="secondary" onClick={history}>
          <ListOrdered />
          My orders
        </button>
      </div>
      <Notice message={message} />
      <Notice message={error} />
      {!menus && !error && <Busy busy label="Finding restaurants…" />}
      {error && (
        <button
          className="secondary"
          onClick={() => {
            show('')
            reload((i) => i + 1)
          }}
        >
          Retry menus
        </button>
      )}
      {menus && menus.length > 0 && (
        <section className="restaurants" aria-label="Restaurants">
          {menus.map((shop) => (
            <button className="shop" key={shop.id} onClick={() => browse(shop)}>
              <DishArt name={shop.key} />
              <span className="shop-info">
                <span>
                  <strong>{shop.name}</strong>
                  <small>
                    {shop.cuisine} · From ₹
                    {Math.min(...shop.dishes.map((item) => item.price)) / 100}
                  </small>
                </span>
                <ArrowRight />
              </span>
            </button>
          ))}
        </section>
      )}
      {menus?.length === 0 && (
        <section className="stack paper empty">
          <Store />
          <h2>No menus available</h2>
          <p>You can still place a test order with a restaurant ID.</p>
          <button className="secondary" onClick={manual}>
            Create test order
          </button>
        </section>
      )}
    </main>
  )
}

export function Menu({
  shop,
  quantities,
  update,
  locked,
}: {
  shop: Shop
  quantities: Record<string, number>
  update: (id: string, delta: number) => void
  locked: boolean
}) {
  return (
    <section className="paper menu">
      <DishArt name={shop.key} />
      <div className="menu-title">
        <p className="kicker">{shop.cuisine}</p>
        <h1>{shop.name}</h1>
      </div>
      {shop.dishes.map((dish) => {
        const qty = quantities[dish.id] ?? 0
        return (
          <div className="row dish" key={dish.id}>
            <div>
              <h3>{dish.name}</h3>
              <p>{money(dish.price)}</p>
            </div>
            {qty === 0 ? (
              <button
                type="button"
                disabled={locked}
                className="add"
                aria-label={'Add ' + dish.name}
                onClick={() => update(dish.id, 1)}
              >
                Add
                <Plus />
              </button>
            ) : (
              <span className="stepper">
                <button
                  type="button"
                  disabled={locked}
                  aria-label={'Remove one ' + dish.name}
                  onClick={() => update(dish.id, -1)}
                >
                  <Minus />
                </button>
                <strong>{qty}</strong>
                <button
                  type="button"
                  disabled={locked || qty >= 20}
                  aria-label={'Add one ' + dish.name}
                  onClick={() => update(dish.id, 1)}
                >
                  <Plus />
                </button>
              </span>
            )}
          </div>
        )
      })}
    </section>
  )
}
