from .birthdays import Birthdays

__red_end_user_data_statement__ = "This cog stores the birthday (month, day, optional year), timezone and age-privacy choice of members who set one."


async def setup(bot):
    await bot.add_cog(Birthdays(bot))
