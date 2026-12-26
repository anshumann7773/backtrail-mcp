from orders import Order


def test_each_customer_pays_for_their_own_order():
    mia = Order("Mia")
    mia.add("Rye bread", 420, count=2)

    leo = Order("Leo")
    leo.add("Croissant", 180, count=3)

    assert leo.total() == 540
