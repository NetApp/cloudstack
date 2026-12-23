/*
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements.  See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership.  The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License.  You may obtain a copy of the License at
 *
 *   http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied. See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */
package org.apache.cloudstack.storage.feign.model;

import com.fasterxml.jackson.annotation.JsonIgnoreProperties;
import com.fasterxml.jackson.annotation.JsonInclude;
import com.fasterxml.jackson.annotation.JsonProperty;

import java.util.ArrayList;
import java.util.List;

/**
 * Request body for the ONTAP file copy API, POST /api/storage/file/copy.
 * Unlike file clone this makes a full copy, and the two files can be in different FlexVolumes.
 */
@JsonIgnoreProperties(ignoreUnknown = true)
@JsonInclude(JsonInclude.Include.NON_NULL)
public class FileCopyRequest {

    @JsonProperty("files_to_copy")
    private List<FileToCopy> filesToCopy = new ArrayList<>();

    public FileCopyRequest() {
    }

    public FileCopyRequest(FileEndpoint source, FileEndpoint destination) {
        this.filesToCopy.add(new FileToCopy(source, destination));
    }

    public List<FileToCopy> getFilesToCopy() {
        return filesToCopy;
    }

    public void setFilesToCopy(List<FileToCopy> filesToCopy) {
        this.filesToCopy = filesToCopy;
    }

    @JsonIgnoreProperties(ignoreUnknown = true)
    @JsonInclude(JsonInclude.Include.NON_NULL)
    public static class FileToCopy {

        @JsonProperty("source")
        private FileEndpoint source;

        @JsonProperty("destination")
        private FileEndpoint destination;

        public FileToCopy() {
        }

        public FileToCopy(FileEndpoint source, FileEndpoint destination) {
            this.source = source;
            this.destination = destination;
        }

        public FileEndpoint getSource() {
            return source;
        }

        public void setSource(FileEndpoint source) {
            this.source = source;
        }

        public FileEndpoint getDestination() {
            return destination;
        }

        public void setDestination(FileEndpoint destination) {
            this.destination = destination;
        }
    }

    /** One side of the copy: a file path relative to the root of the FlexVolume. */
    @JsonIgnoreProperties(ignoreUnknown = true)
    @JsonInclude(JsonInclude.Include.NON_NULL)
    public static class FileEndpoint {

        @JsonProperty("path")
        private String path;

        @JsonProperty("volume")
        private FileCloneRequest.VolumeRef volume;

        @JsonProperty("svm")
        private SvmRef svm;

        public FileEndpoint() {
        }

        public FileEndpoint(String svmName, String flexVolUuid, String flexVolName, String path) {
            this.path = path;
            this.volume = new FileCloneRequest.VolumeRef(flexVolUuid, flexVolName);
            this.svm = new SvmRef(svmName);
        }

        public String getPath() {
            return path;
        }

        public void setPath(String path) {
            this.path = path;
        }

        public FileCloneRequest.VolumeRef getVolume() {
            return volume;
        }

        public void setVolume(FileCloneRequest.VolumeRef volume) {
            this.volume = volume;
        }

        public SvmRef getSvm() {
            return svm;
        }

        public void setSvm(SvmRef svm) {
            this.svm = svm;
        }
    }

    @JsonIgnoreProperties(ignoreUnknown = true)
    @JsonInclude(JsonInclude.Include.NON_NULL)
    public static class SvmRef {

        @JsonProperty("name")
        private String name;

        public SvmRef() {
        }

        public SvmRef(String name) {
            this.name = name;
        }

        public String getName() {
            return name;
        }

        public void setName(String name) {
            this.name = name;
        }
    }

    @Override
    public String toString() {
        StringBuilder sb = new StringBuilder("FileCopyRequest{");
        for (FileToCopy f : filesToCopy) {
            sb.append("[").append(f.getSource() != null ? f.getSource().getPath() : null)
                    .append(" -> ").append(f.getDestination() != null ? f.getDestination().getPath() : null).append("]");
        }
        return sb.append("}").toString();
    }
}
