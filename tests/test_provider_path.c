#include "kilix_object_detect.h"
#include "kilix_sound_detect.h"
#include <stdio.h>
#include <string.h>

int main(void)
{
    char object[1024], sound[1024];
    kod_bundled_tool("fixture-provider", object, sizeof(object));
    ksd_bundled_tool("fixture-provider", sound, sizeof(sound));
    if (!strstr(object, "/../tools/fixture-provider") || strcmp(object, sound)) {
        fputs("both resolvers must select the bundled executable\n", stderr);
        return 1;
    }
    return 0;
}
