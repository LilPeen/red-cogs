from .pictrigger import PicTrigger

__red_end_user_data_statement__ = ("PicTrigger stores the picture triggers admins add (a name to look for and a reply). "
                                   "Posted pictures are sent to the vision server the bot owner configured, to be described; "
                                   "nothing about them is stored.")


async def setup(bot):
    await bot.add_cog(PicTrigger(bot))
