from cynthia.daemons.service import ServiceDaemon


class SampleDaemon(ServiceDaemon):
    """Handle echo requests in a separate process."""

    @property
    def operations(self):
        return {"echo": self.echo, "status": self.ready}

    async def echo(self, text):
        return {"text": text}
