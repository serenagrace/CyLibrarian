"""Register Canalave cog commands after the host reloads its command tree."""


class Application:
    def __init__(self, client):
        self.client = client

    def apps(self):
        cog = self.client.get_cog("LibrarianCog")
        if cog is None:
            raise RuntimeError("Canalave cog is not loaded.")
        return [
            command
            for command in cog.get_app_commands()
            if self.client.tree.get_command(command.name) is not command
        ]


__application__ = Application
