from .linkfix import LinkFix

__red_end_user_data_statement__ = "This cog stores no user data. It downloads media from links people post, only to re-post it in the same channel."


async def setup(bot):
    await bot.add_cog(LinkFix(bot))
