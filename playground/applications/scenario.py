from settings import Settings
from worker import Worker

settings = Settings("blue")
worker = Worker(settings)
print("worker.before=", worker.label(), sep="")
settings.update("green")
print("settings.after=", settings.color, sep="")
print("worker.after=", worker.label(), sep="")
