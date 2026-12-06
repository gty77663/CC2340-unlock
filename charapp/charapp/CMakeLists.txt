# ========================================================================================================
# DO NOT MODIFY: This file is system-owned by default - any manual changes will be overwritten on edits
#   to <project>/.ccs/project.json file unless user explicitly takes this file's ownership.
#
# To take ownership of this file for making manual changes, set 'updateMakefilesAutomatically' to 'false'
#   in <project>/.ccs/project.json file.
#
# Notes:
#  * This file is expected to be source-controlled as part of the project
#  * This file is automatically updated on edits to <project>/.ccs/project.json file by default
#
# @system-owned-by-default
# ========================================================================================================


cmake_minimum_required(VERSION 4.4)

set(CMAKE_SYSTEM_NAME Generic)
set(CMAKE_MAKE_PROGRAM "ninja" CACHE FILEPATH "Ninja")
set(CMAKE_SKIP_INSTALL_RULES ON CACHE BOOL "Skip install rules" FORCE)


# Required configuration fragment-files
#
set(_required__build_common "build-common-01.00.00.cmake")
set(_required__build_dependencies "build-dependencies-01.00.00.cmake")


# Resolves and includes a versioned required configuration fragment-file
#
macro(ccs_include_configuration_fragment arg_icf__required_file arg_icf__file_name_glob)

    unset(_resolved_file)

    block(PROPAGATE _resolved_file)
        set(_required_file "${CCS_CONFIG_DIR}/${arg_icf__required_file}")
        set(_file_name_glob "${CCS_CONFIG_DIR}/${arg_icf__file_name_glob}")

        if(EXISTS "${_required_file}")
            set(_resolved_file "${_required_file}")

        else()
            file(GLOB _available_files LIST_DIRECTORIES false "${_file_name_glob}")
            list(POP_BACK _available_files _available_file)
            if(DEFINED _available_file)
                set(_resolved_file "${_available_file}")

                cmake_path(GET _available_file FILENAME _available_file_name)
                set(_message "")
                string(APPEND _message "!WARNING: Unable to resolve required fragment-file: ${_required_file}\n")
                string(APPEND _message "   This project may not build as expected - please upgrade your IDE to latest available version\n")
                string(APPEND _message "   Using currently available '${_available_file_name}' as fall-back ...\n")
                message("${_message}")

            else()
                message(FATAL_ERROR " Unable to resolve required fragment-file: ${_required_file}\n This project cannot be built with this IDE - please upgrade your IDE to latest available version\n")
                
            endif()
        endif()
    endblock()

    if(DEFINED _resolved_file)
        include("${_resolved_file}")
    endif()

endmacro()


# Include configuration fragment-files
#
ccs_include_configuration_fragment("${_required__build_common}" "build-common-*.cmake")
ccs_include_configuration_fragment("${_required__build_dependencies}" "build-dependencies-*.cmake")
include("${CCS_CONFIG_DIR}/build-overrides.cmake" OPTIONAL)


# Initialize, declare the project, and include project-specific fragment-files - order is important
#
ccs_initialize()
project("${CCS_PROJECT_NAME}" NONE)
ccs_include_project_fragments()


# Collect all buildable source-file paths for this project
#
ccs_collect_project_sources()


# Generate rules for all tools enabled for this project
#
ccs_generate_toolchain_rules()
