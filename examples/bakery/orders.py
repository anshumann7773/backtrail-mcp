"""Orders of a small bakery. Prices are in cents."""


class Line:
    def __init__(self, name, price, count):
        self.name = name
        self.price = price
        self.count = count

    @property
    def cost(self):
        return self.price * self.count


class Order:
    def __init__(self, customer, lines=[]):
        self.customer = customer
        self.lines = lines

    def add(self, name, price, count=1):
        self.lines.append(Line(name, price, count))

    def total(self):
        total = 0
        for line in self.lines:
            total += line.cost
        return total
