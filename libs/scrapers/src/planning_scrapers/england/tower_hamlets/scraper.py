from planning_scraping.idox import Idox, IdoxRecord


class ApplicationRecord(IdoxRecord):
    pass


class Adapter(Idox):
    model = ApplicationRecord
