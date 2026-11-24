class Worker:
    def __init__(self, settings):
        self.color = settings.color

    def label(self):
        return self.color
