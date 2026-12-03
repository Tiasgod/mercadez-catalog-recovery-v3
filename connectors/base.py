from abc import ABC, abstractmethod
class AccessDenied(Exception): pass
class TemporaryFailure(Exception): pass
class InvalidSource(Exception): pass
class Connector(ABC):
    @abstractmethod
    def fetch(self, store, category, cursor): ...
