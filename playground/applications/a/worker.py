class Worker:
    def __init__(self, settings):
        self.settings = settings

    def label(self):
        return self.settings.color
