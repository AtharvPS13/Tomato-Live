import { lazy } from 'react'
import type { Client } from '../api/client'
import Customer from '../features/customer/Customer'
const Restaurant = lazy(() => import('../features/restaurant/Restaurant'))
const Rider = lazy(() => import('../features/rider/Rider'))
export default function Live({ client }: { client: Client }) {
  switch (client.actor.role) {
    case 'customer':
      return <Customer client={client} />
    case 'restaurant':
      return <Restaurant client={client} />
    case 'rider':
      return <Rider client={client} />
    default:
      return (
        <main id="main" className="narrow stack paper">
          <h1>Unsupported role</h1>
          <p>Sign out to use a customer, restaurant or rider account.</p>
        </main>
      )
  }
}
